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

Evidence of a refusal comes from public interfaces only: gale-key's reply to the order, its status on the
operator socket, systemd (systemctl show), and the journal of gale-key.service (sudo journalctl -u). The
private key log file is not read.

The station hosts are probed by address, from the host half's file HOSTS_FILE (read once, then deleted); the
addresses are never written to a record or printed, and each connect must fail with errno ENETUNREACH (the VM has
no network device: `ip -o link` shows lo only). Any other outcome is CANNOT RUN, or a failed check when it connects.

The radio end is absent, not simulated: the VM has no radio and no sound device, and gale-rx runs as
the install left it (no_radio). That is enough for this order: the prepare of the clear step touches
neither the radio nor CAT (gale-key's step_gates, the PTT_CLEAR_STEP branch, and gale-rx's
req_step_prepare for a step that keys nothing), and the one question of #148 is whether gale-key takes
the order from the controller's control group.

The controller-cgroup mode (run.json "sender": "controller-cgroup", the host half's --sender controller-cgroup)
replaces only the order after the controller starts, and puts CGROUP_PREFIX before every check name. Steps 1 to 3
are the same. Then the real installed gale-rx.service is started with systemctl (radio = none, as a fresh station
has it) and waited for until it is active with a ControlGroup. A sender process the test starts is moved, as root,
into that running control group by writing its pid to /sys/fs/cgroup<ControlGroup>/cgroup.procs, and
/proc/<pid>/cgroup is checked to show exactly that group. The sender sends gale-key the order gale-rx builds
(tools/gale_rx.py:6659, sent as ask_socket does at :2393) over gale-key's real socket. It never sends the act. The
reply must be ok with a confirm phrase. gale-key's journal must show controller-found after gale-rx started and
before the reply. gale-key's and gale-rx.service's MainPID, InvocationID and NRestarts must be unchanged. The senders
of step 5 are then still refused. In red, the order from the process in gale-rx.service's group is still refused, and
the result line is CGROUP_RED_LINE. The sender is the test, not gale-rx's code. So this mode does not prove that
gale-rx's own code sends the order, nor the core -> gale-rx route (that needs a radio, or gale-rx's --test-fakes,
which is not used).
"""
import errno
import hashlib
import json
import os
import pwd
import re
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
HOSTS_FILE = "hosts.addr"               # NAME -> address, written by the host half for this run only (deleted after reading)
# gale-key's public log: each event is a line on its stderr, so in the journal of gale-key.service
# (tools/gale_key.py KeyLog.write_record, :1235): "gale-key: <utc> <EVENT> <json>". The private key log file is not read.
JOURNAL_LINE = re.compile(r"^gale-key: \S+ ([A-Z0-9_-]+) (\{.*\})$")
RED_LINE = "RED: controller started, order still refused"
# The second mode (run.json "sender"): the host half's --sender. Its checks all carry CGROUP_PREFIX.
SENDER_CORE, SENDER_CGROUP = "core-route", "controller-cgroup"
CGROUP_PREFIX = "controller-cgroup mode: "
CGROUP_RED_LINE = ("RED (controller-cgroup mode): gale-rx.service started, the order from a process in its control group "
                   "still refused")
CGROUP_FS = "/sys/fs/cgroup"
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
        self.cannots = []
        self.hosts = []
        self.secrets = []  # strings that never go into a record (the station hosts' addresses)
        self.prefix = ""   # put before every check name: CGROUP_PREFIX in the controller-cgroup mode

    def note(self, name, **facts):
        self._write({"note": name, **facts})

    def check(self, name, ok, **facts):
        name = self.prefix + name  # "" in the core-route mode: its names are as they were
        self._write({"check": name, "pass": bool(ok), **facts})
        if not ok:
            self.failed += 1
        return bool(ok)

    def result(self, name, **facts):
        """A named outcome of the run, a record of its own: the verdict never rests on a note."""
        self._write({"result": name, **facts})

    def cannot(self, reason):
        """This check cannot run: recorded now, the run goes on, and it ends CANNOT RUN (never a pass)."""
        self.cannots.append(reason)
        self.note("cannot run", reason=reason)

    def _write(self, rec):
        line = json.dumps(rec, sort_keys=True, default=str)
        for secret in self.secrets:
            line = line.replace(secret, "<address>")
        self.f.write(line + "\n")
        self.f.flush()
        print(line, flush=True)


def run(cmd, timeout=120, check=True, env=None):
    r = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                       timeout=timeout, text=True, env=env)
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


def gale_key_events():
    """gale-key's events from the journal of its unit (its stderr): a list of (event, fields), oldest first."""
    sudo("journalctl", "--sync", check=False)
    r = sudo("journalctl", "-u", GALE_KEY_UNIT, "-b", "-o", "cat", "--no-pager", check=False)
    if r.returncode != 0:
        raise CannotRun(f"journalctl -u {GALE_KEY_UNIT} does not answer: {r.stdout[-300:]}")
    out = []
    for ln in r.stdout.splitlines():
        m = JOURNAL_LINE.match(ln.strip())
        if not m:
            continue
        try:
            out.append((m[1].lower(), json.loads(m[2])))
        except ValueError:
            pass
    return out


ORDER_CMD = ORDER["cmd"]                # the cmd every order of this test sends: only its refusals are counted


def refusals(cmd=ORDER_CMD):
    """gale-key's ORDER-REFUSED events for one cmd (the one the check sent): a refusal of another cmd is not counted."""
    return [f for e, f in gale_key_events() if e == "order-refused" and f.get("cmd") == cmd]


def reply_reason(rep):
    """The reason in a reply, or None when the reply has none (then no refusal is matched on its reason)."""
    r = rep.get("reason") if isinstance(rep, dict) else None
    return r if isinstance(r, str) and r else None


def new_refusals(before, limit, reason=None, contains=None, cmd=ORDER_CMD):
    """The refusals of `cmd` gale-key logged after the first `before` (a count taken from refusals(cmd)), with
    exactly `reason` when given (the reply's) and with `contains` in the reason when given: waits up to `limit` s
    for one to reach the journal."""
    t = time.monotonic()
    while True:
        got = [x for x in refusals(cmd)[before:]
               if (reason is None or x.get("reason") == reason)
               and (contains is None or contains in str(x.get("reason")))]
        if got or time.monotonic() - t >= limit:
            return got
        time.sleep(1.0)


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
    """The direct order, as a program that is not the controller sends it: prints the sender's own control group,
    then gale-key's reply line."""
    return ("import json,socket;print(json.dumps({'sender_cgroup':open('/proc/self/cgroup').read().strip()}),flush=True);"
            "s=socket.socket(socket.AF_UNIX);s.settimeout(10);s.connect(%r);"
            "s.sendall(json.dumps(%r).encode()+b'\\n');print(s.makefile().readline().strip())" % (KEY_SOCK, ORDER))


def sender_cgroup(text):
    for ln in (text or "").splitlines():
        try:
            got = json.loads(ln)
        except ValueError:
            continue
        if isinstance(got, dict) and "sender_cgroup" in got:
            return got["sender_cgroup"]
    return None


def last_json(text):
    for ln in reversed((text or "").strip().splitlines()):
        try:
            got = json.loads(ln)
            if isinstance(got, dict) and "sender_cgroup" not in got:
                return got
        except ValueError:
            continue
    return None


def refused(rep):
    return isinstance(rep, dict) and rep.get("ok") is False and rep.get("exit") == 2 and rep.get("keyed") is False


def read_hosts(share, names):
    """The addresses of the station hosts, from the host half's file; the file is deleted once read."""
    path = os.path.join(share, HOSTS_FILE)
    try:
        addrs = json.load(open(path, encoding="ascii"))
    except (OSError, ValueError):
        raise CannotRun("the host half gave no addresses for the station hosts") from None
    finally:
        try:
            os.remove(path)
        except OSError:
            pass
    if sorted(addrs) != sorted(names):
        raise CannotRun("the station hosts of run.json and of the address file differ")
    return [{"name": n, "addr": addrs[n]} for n in names]


def isolation(c, hosts):
    cards = "/proc/asound/cards"
    text = open(cards, encoding="ascii", errors="replace").read() if os.path.exists(cards) else ""
    snd = sorted(os.listdir("/dev/snd")) if os.path.isdir("/dev/snd") else []
    c.check("no sound device", not [n for n in snd if n.startswith(("pcm", "control"))]
            and (not text.strip() or "no soundcards" in text), dev_snd=snd)
    ports = sorted(n for n in os.listdir("/dev") if n.startswith(("ttyUSB", "ttyACM", "scu17")))
    c.check("no radio port", not ports, ports=ports)
    r = run(["ip", "-o", "link"], check=False)
    if r.returncode != 0:
        raise CannotRun(f"ip -o link: exit {r.returncode}: {r.stdout[-300:]}")
    links = sorted(m[1] for m in (re.match(r"\d+:\s+([^:@\s]+)", ln) for ln in r.stdout.splitlines()) if m)
    c.check("no network device: the guest's links are lo only", links == ["lo"], links=links)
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
                if e.errno != errno.ENETUNREACH:
                    # Refused, timed out, host unreachable ...: something else answered or failed. Never a pass.
                    raise CannotRun(f"station host {h['name']} port {port}: connect failed with "
                                    f"{errno.errorcode.get(e.errno, type(e).__name__)}, not ENETUNREACH") from None
                reached, why = False, "ENETUNREACH"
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
    # install_gale_key.sh installs tools/gale_msg.py beside gale_key.py, and that file is mARScom-web's: this repo
    # has none. On a station it comes from the installed tree, where build_tree put it (scripts/install.sh, the
    # station-files.txt copy) and where scripts/station_radio.py copies the key modules from. So the test takes
    # the image's own installed copy into its extract; it is the same file in green and red.
    msg = os.path.join(tree, "tools", "gale_msg.py")
    if not os.path.exists(msg):
        src_msg = os.path.join(TREE, "tools", "gale_msg.py")
        if not os.path.isfile(src_msg):
            raise CannotRun(f"{src_msg} is not in the image: install_gale_key.sh needs tools/gale_msg.py")
        shutil.copyfile(src_msg, msg)
        c.note("tools/gale_msg.py for install_gale_key.sh, from the image's installed tree", src=src_msg,
               sha256=sha256(msg))
    r = run(["bash", os.path.join(tree, "scripts", "install_gale_key.sh"), "--ptt-line", "rts", "--audio-card",
             "LateProofNone", "--audio-group", "audio", "--scu17-serial", "LATEPROOF148"], timeout=300, check=False)
    c.note("install_gale_key.sh", exit=r.returncode, tail=r.stdout[-1500:])
    if r.returncode != 0:
        raise CannotRun(f"install_gale_key.sh exit {r.returncode}")
    c.check("the installed gale_key.py is the one this mode ships", sha256(INSTALLED_KEY) == want, want=want)
    versions(c, "after the install")


def user_env():
    """The environment for systemctl --user and systemd-run --user on a serial-console shell."""
    env = dict(os.environ)
    rd = f"/run/user/{os.getuid()}"
    env["XDG_RUNTIME_DIR"] = rd
    env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={rd}/bus"
    return env


def user_manager_up():
    r = run(["systemctl", "--user", "is-system-running"], check=False, env=user_env())
    return r.stdout.strip() in ("running", "degraded")


def ensure_user_manager(c):
    """A user manager for the station user, inside the VM only (the guest half is started by the host half in the
    VM and checks systemd-detect-virt first): set XDG_RUNTIME_DIR properly, and enable lingering if needed.
    Returns None when it is up, else the reason it is not."""
    if user_manager_up():
        os.environ.update({k: v for k, v in user_env().items() if k in ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS")})
        return None
    sudo("loginctl", "enable-linger", user_name(), check=False)
    t = time.monotonic()
    while time.monotonic() - t < 40:
        if user_manager_up():
            os.environ.update({k: v for k, v in user_env().items() if k in ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS")})
            c.note("user manager", lingering_enabled=True)
            return None
        time.sleep(1.0)
    return "no user manager for the station user (systemctl --user is-system-running) even with lingering enabled"


def user_name():
    return pwd.getpwuid(os.getuid()).pw_name


def send_order(cmd, env=None):
    r = run(cmd, timeout=60, check=False, env=env)
    return last_json(r.stdout), sender_cgroup(r.stdout), r


def user_unit_cmd():
    return ["systemd-run", "--user", "--quiet", "--wait", "--pipe", "--collect", f"--unit={CONTROLLER_UNIT}",
            sys.executable, "-I", "-c", order_code()]


def looks_like_user_unit(cg):
    return bool(cg) and "/user@" in cg and cg.endswith("/" + CONTROLLER_UNIT) and "/system.slice/" not in cg


def body(c, share, conf):
    if run(["systemd-detect-virt", "-q"], check=False).returncode != 0:
        raise CannotRun("this is not a virtual machine: the guest half runs only in the throwaway VM")
    sudo("true")
    isolation(c, c.hosts)
    user_bad = ensure_user_manager(c)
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
    n0 = len(refusals())
    rep, _cg, _r = send_order([sys.executable, "-I", "-c", order_code()])
    c.check("controller stopped: an order is refused with the status's reason",
            refused(rep) and bool(why) and why[0] in str(rep.get("reason")), reply=rep)
    logged = new_refusals(n0, 10, reason=reply_reason(rep))
    c.check("controller stopped: gale-key's journal records that refusal (ORDER-REFUSED) with the same reason",
            len(logged) == 1 and isinstance(rep, dict) and logged[0].get("reason") == rep.get("reason"),
            journal_reasons=[x.get("reason") for x in logged])

    # The case 1a59661 repairs: the system gale-rx.service is stopped, and a USER unit of the same name sends
    # an order. It is refused, and gale-key must not take that unit for the controller (it stays unresolved).
    name = "controller stopped: an order from a user unit named gale-rx.service is refused, gale-key stays unresolved"
    if unit_show(CONTROLLER_UNIT, "ActiveState")["ActiveState"] not in ("inactive", "failed"):
        raise CannotRun(f"the system {CONTROLLER_UNIT} is not stopped")
    if user_bad:
        c.cannot(f"{name}: {user_bad}")
    else:
        n1 = len(refusals())
        rep, cg, r = send_order(user_unit_cmd(), env=user_env())
        if rep is None or not looks_like_user_unit(cg):
            c.cannot(f"{name}: the transient user unit did not run the order (sender cgroup {cg!r}): {r.stdout[-300:]}")
        else:
            logged = new_refusals(n1, 10, reason=reply_reason(rep))
            after = ask_unix(KEY_SOCK, {"cmd": "status"})
            c.check(name, refused(rep) and bool(why) and why[0] in str(rep.get("reason")) and len(logged) == 1
                    and after.get("controller_cgroup") == "unresolved",
                    reply=rep, sender_cgroup=cg, journal_reasons=[x.get("reason") for x in logged],
                    controller_cgroup=after.get("controller_cgroup"))

    if conf.get("sender", SENDER_CORE) == SENDER_CGROUP:
        return controller_cgroup_route(c, conf, unit, why, ident, last_key_ns, user_bad)

    # -- 4. the controller started with systemctl: its next order is accepted, gale-key not restarted --
    events0 = len(gale_key_events())  # every event before this line was logged before gale-rx started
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
    n2 = len(refusals())
    rep, core_err = None, None
    try:
        rep = ask_core({"cmd": "step_prepare", "step": STEP})
    except (OSError, ValueError) as e:
        core_err = type(e).__name__  # the core answered an error or closed: what gale-key's journal shows decides
    accepted = (isinstance(rep, dict) and rep.get("ok") is True and bool(rep.get("prepare_id"))
                and bool(((rep.get("confirm") or {}).get("phrase"))))
    events1 = gale_key_events()  # read at once after the reply: what it holds was logged before the reply
    red = conf["mode"] == "red"
    stopped = why[0] if why else None  # the stopped-controller reason of step 3 (gale-key's status and refusal)
    if accepted:
        gk_refused = new_refusals(n2, 0)
    elif red:
        # Red: a refusal counts only when it is a prepare refusal logged after the controller started (n2) and
        # carries the stopped/unresolved-controller reason. Any other stays CANNOT RUN.
        gk_refused = new_refusals(n2, 10, contains=stopped) if stopped else []
    else:
        gk_refused = new_refusals(n2, 10)
    if not accepted and not gk_refused:
        # No acceptance and no refusal by gale-key: the core or the controller stopped the order before gale-key.
        # The route this test needs is missing; that is reported, never passed and never worked around.
        c.note("the core's step_prepare reply", reply=rep, error=core_err)
        raise CannotRun("the controller's order did not reach gale-key: the core's step route to gale-rx is missing "
                        "or refused, and gale-key's journal shows no refusal (reply recorded above)")
    c.check("controller started: its next order is accepted", accepted,
            reply={k: (rep or {}).get(k) for k in ("ok", "reason", "error", "step", "confirm", "exit")}, core_error=core_err,
            gale_key_refused=[r_.get("reason") for r_ in gk_refused])
    c.check("controller started: gale-key refused no order from it", not gk_refused,
            refused=[r_.get("reason") for r_ in gk_refused])
    if not red:
        # Green only (the red file, d90913f^, has no such event): gale-key found the controller late, logged
        # after gale-rx started and before the reply to the accepted order. Once only, before the reply.
        found = [i for i, (e, _f) in enumerate(events1) if e == "controller-found"]
        c.check("controller started: gale-key logged controller-found after gale-rx started, before the accepted order's reply",
                accepted and len(found) == 1 and found[0] >= events0,
                accepted=accepted, events_before_start=events0, found_at=found, events_at_reply=len(events1))
    if red and not accepted and gk_refused:
        c.result(RED_LINE, reasons=[r_.get("reason") for r_ in gk_refused], core_reply_ok=(rep or {}).get("ok"),
                 core_error=core_err)
    c.note("gale-key's events after the controller started", events=[e for e, _f in gale_key_events()][-20:])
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
    return still_refused(c, unit, why, last_key_ns, user_bad)


def still_refused(c, unit, why, last_key_ns, user_bad):
    """Steps 5 and 6 of both modes: a program that is not the controller is still refused; nothing keyed."""
    # -- 5. a program that is not the controller is still refused --
    user = user_name()
    senders = {
        "a plain process": ([sys.executable, "-I", "-c", order_code()], None),
        "a transient system unit": (["sudo", "-n", "systemd-run", "--quiet", "--wait", "--pipe", "--collect",
                                     "-p", f"User={user}", "--unit=lateproof-not-controller",
                                     sys.executable, "-I", "-c", order_code()], None),
        "a transient user unit named gale-rx.service": (user_unit_cmd(), user_env()),
    }
    for who, (cmd, env) in senders.items():
        if env is not None and user_bad:
            c.cannot(f"an order from {who} is refused: {user_bad}")
            continue
        n3 = len(refusals())
        rep, cg, r = send_order(cmd, env=env)
        if env is not None and (rep is None or not looks_like_user_unit(cg)):
            c.cannot(f"an order from {who} is refused: the transient user unit did not run the order "
                     f"(sender cgroup {cg!r}): {r.stdout[-300:]}")
            continue
        logged = new_refusals(n3, 10, reason=reply_reason(rep))
        c.check(f"an order from {who} is refused", refused(rep) and bool(unit) and unit in str(rep.get("reason"))
                and not (why and why[0] in str(rep.get("reason"))) and len(logged) == 1,
                reply=rep, exit=r.returncode, sender_cgroup=cg, journal_reasons=[x.get("reason") for x in logged],
                out=None if rep is not None else r.stdout[-400:])

    # -- 6. nothing keyed --
    st = ask_unix(KEY_SOCK, {"cmd": "status"})
    c.check("nothing keyed", st.get("keyed") is False and st.get("last_key_ns") == last_key_ns
            and st.get("ptt_port") == "not held", keyed=st.get("keyed"), last_key_ns=st.get("last_key_ns"),
            ptt_port=st.get("ptt_port"))
    events = sorted({e for e, _f in gale_key_events()})
    c.check("gale-key's journal has no key, held port, grant, step or marker event",
            not [e for e in events if e in KEY_EVENTS], events=events)
    if c.cannots:
        return EXIT_CANNOT
    return EXIT_FAIL if c.failed else EXIT_PASS


# ---- the controller-cgroup mode (run.json "sender": "controller-cgroup") ------------------------------------
# The core -> gale-rx route cannot run in this VM: gale-rx runs with radio = none, and step_peer_refusal
# (tools/gale_rx.py:5599-5603) then refuses every step from the core. The radio simulators run only under gale-rx's
# --test-fakes (tests/radio_sims.py:6-7), which changes how the installed gale-rx runs, so it is not used. This mode
# proves the part of #148 that lives in gale-key and systemd, with no stand-in for either: gale-key's decision rests
# only on the peer's control group (from_controller, tools/gale_key.py:2293-2300). A process the test starts joins
# the REAL control group of the running gale-rx.service and sends gale-key the order gale-rx would carry.

def sender_code():
    """The test's sender: prints its pid, then for each "go" line on stdin prints its own control group and sends
    gale-key one order, exactly as gale-rx sends it (ask_socket, tools/gale_rx.py:2393: json.dumps(req) and a newline;
    the message is req_step_prepare's, tools/gale_rx.py:6659, {"cmd": "prepare", "kind": "step:" + step}), then prints
    gale-key's reply line. Any other line ends it. It never sends the act of the step (the typed CLEAR)."""
    return ("import json,os,socket,sys\n"
            "print(json.dumps({'sender_pid':os.getpid()}),flush=True)\n"
            "for ln in sys.stdin:\n"
            "    if ln.strip()!='go':\n"
            "        break\n"
            "    print(json.dumps({'sender_cgroup':open('/proc/self/cgroup').read().strip()}),flush=True)\n"
            "    try:\n"
            "        s=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM);s.settimeout(10);s.connect(%r)\n"
            "        s.sendall(json.dumps(%r).encode()+b'\\n')\n"
            "        print(s.makefile().readline().strip(),flush=True);s.close()\n"
            "    except OSError as e:\n"
            "        print(json.dumps({'send_error':type(e).__name__}),flush=True)\n" % (KEY_SOCK, ORDER))


class Sender:
    """The sender process, started by the test as the station user. Its lines are read from the pipe's fd with a
    time limit (select on the raw fd, no read-ahead buffer in between)."""

    def __init__(self):
        import select
        self.select = select.select
        self.p = subprocess.Popen([sys.executable, "-I", "-c", sender_code()], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        self.buf = b""
        first = self.line(15)
        self.pid = first.get("sender_pid") if isinstance(first, dict) else None
        if self.pid != self.p.pid:
            raise CannotRun(f"the sender did not report its own pid ({first!r})")

    def line(self, limit):
        fd = self.p.stdout.fileno()
        end = time.monotonic() + limit
        while b"\n" not in self.buf:
            left = end - time.monotonic()
            if left <= 0 or not self.select([fd], [], [], left)[0]:
                raise CannotRun(f"the sender gave no line within {limit:g} s")
            d = os.read(fd, 65536)
            if not d:
                raise CannotRun(f"the sender ended (exit {self.p.poll()}): {self.buf[-300:]!r}")
            self.buf += d
        ln, self.buf = self.buf.split(b"\n", 1)
        try:
            return json.loads(ln)
        except ValueError:
            raise CannotRun(f"the sender wrote a line that is not JSON: {ln[-300:]!r}") from None

    def order(self):
        """One order: (the sender's own /proc/self/cgroup text, gale-key's reply or None, send error or None)."""
        self.p.stdin.write(b"go\n")
        self.p.stdin.flush()
        cg = self.line(15)
        rep = self.line(30)
        if not isinstance(cg, dict) or "sender_cgroup" not in cg:
            raise CannotRun(f"the sender did not report its control group ({cg!r})")
        if isinstance(rep, dict) and "send_error" in rep:
            return cg["sender_cgroup"], None, rep["send_error"]
        return cg["sender_cgroup"], (rep if isinstance(rep, dict) else None), None

    def close(self):
        try:
            self.p.stdin.write(b"quit\n")
            self.p.stdin.close()
        except OSError:
            pass
        try:
            return self.p.wait(10)
        except subprocess.TimeoutExpired:
            self.p.kill()
            return self.p.wait(10)


def proc_cgroup(pid):
    """The "0::" path of /proc/<pid>/cgroup (gale-key's own reading, cgroup_v2_path), or None."""
    try:
        text = open(f"/proc/{int(pid)}/cgroup", encoding="ascii").read()
    except (OSError, ValueError, TypeError):
        return None
    return cgroup_v2_path_of(text)


def cgroup2_mounted():
    """True when the last mount on /sys/fs/cgroup is cgroup2 (the unified hierarchy gale-key reads)."""
    fstype = None
    for ln in open("/proc/self/mounts", encoding="utf-8", errors="replace"):
        f = ln.split()
        if len(f) >= 3 and f[1] == CGROUP_FS:
            fstype = f[2]
    return fstype == "cgroup2"


def unit_group_path(cg):
    """cg when it is a ControlGroup systemd can have written for the controller unit (one absolute normal path ending
    in /gale-rx.service), else None: the path the test writes a pid under is never anything else."""
    if (isinstance(cg, str) and cg.startswith("/") and not cg.startswith("//") and "\n" not in cg
            and os.path.normpath(cg) == cg and cg.endswith("/" + CONTROLLER_UNIT) and ".." not in cg.split("/")):
        return cg
    return None


def shown_reply(rep):
    """gale-key's reply for the record: the one-shot token is never written (it is not used, and it expires)."""
    if not isinstance(rep, dict):
        return rep
    return {k: ("<token, never used>" if k == "token" else v) for k, v in rep.items()}


RX_IDENT = ("MainPID", "InvocationID", "NRestarts", "ActiveState", "ControlGroup")


def controller_cgroup_route(c, conf, unit, why, ident, last_key_ns, user_bad):
    red = conf["mode"] == "red"
    stopped = why[0] if why else None  # the stopped-controller reason of step 3 (gale-key's status and refusal)

    # -- 4. the real installed gale-rx.service started with systemctl (radio = none, as a fresh station has it) --
    events0 = len(gale_key_events())  # every event before this line was logged before gale-rx started
    sudo("systemctl", "start", CONTROLLER_UNIT)

    def rx_up():
        s = unit_show(CONTROLLER_UNIT, "ActiveState", "ControlGroup", "MainPID")
        return s.get("ActiveState") == "active" and bool(s.get("ControlGroup")) and s.get("MainPID") not in (None, "", "0")
    wait(f"{CONTROLLER_UNIT} active with a ControlGroup", rx_up, CONTROLLER_UP_S)
    rx0 = unit_show(CONTROLLER_UNIT, *RX_IDENT)
    cg = unit_group_path(rx0.get("ControlGroup"))
    main_cg = proc_cgroup(rx0.get("MainPID"))
    c.note("gale-rx.service started", **rx0, main_pid_cgroup=main_cg)
    c.check("gale-rx.service started with systemctl: active, with a control group, its MainPID in it "
            "(the real installed unit, radio = none)",
            rx0.get("ActiveState") == "active" and cg is not None and main_cg == cg,
            control_group=rx0.get("ControlGroup"), main_pid_cgroup=main_cg)
    if cg is None:
        raise CannotRun(f"{CONTROLLER_UNIT}'s ControlGroup {rx0.get('ControlGroup')!r} is not one path ending in "
                        f"/{CONTROLLER_UNIT}: no pid is written under it")
    if not cgroup2_mounted():
        raise CannotRun(f"{CGROUP_FS} is not the cgroup2 (unified) hierarchy gale-key reads")
    group_dir = CGROUP_FS + cg
    try:
        subtree = open(os.path.join(group_dir, "cgroup.subtree_control"), encoding="ascii").read().strip()
    except OSError as e:
        raise CannotRun(f"{group_dir}/cgroup.subtree_control cannot be read ({type(e).__name__})") from None
    if subtree:
        # A group that hands controllers to children takes no process itself (cgroup v2's no-internal-process rule).
        raise CannotRun(f"{CONTROLLER_UNIT}'s group delegates controllers ({subtree}): a process cannot join it")

    # -- 5. the test's sender joins the running gale-rx.service's control group, as root, by its cgroup.procs --
    sender = Sender()
    try:
        before = proc_cgroup(sender.pid)
        r = sudo("sh", "-c", 'printf "%s\\n" "$1" > "$2"', "sh", str(sender.pid), os.path.join(group_dir, "cgroup.procs"),
                 check=False)
        moved = proc_cgroup(sender.pid)
        c.check("the test's sender joined the running gale-rx.service's control group: /proc/<pid>/cgroup shows exactly "
                "its ControlGroup", r.returncode == 0 and moved == cg and before != cg,
                before=before, after=moved, control_group=cg, write_exit=r.returncode, write_out=r.stdout[-300:])
        if moved != cg:
            raise CannotRun(f"the sender is not in {CONTROLLER_UNIT}'s group after the write (it is in {moved!r})")
        n2 = len(refusals())
        own_cg, rep, send_err = sender.order()
        events1 = gale_key_events()  # read at once after the reply: what it holds was logged before the reply
        if rep is None:
            raise CannotRun(f"gale-key gave the sender no reply ({send_err})")
        confirm = rep.get("confirm") or {}
        accepted = (rep.get("ok") is True and rep.get("exit") == 0 and bool(rep.get("token"))
                    and confirm.get("kind") == "step" and confirm.get("step") == STEP and bool(confirm.get("phrase")))
        if accepted:
            gk_refused = new_refusals(n2, 0)
        elif red:
            # Red: a refusal counts only when it is a prepare refusal logged after gale-rx started (n2) and carries
            # the stopped/unresolved-controller reason of step 3.
            gk_refused = new_refusals(n2, 10, contains=stopped) if stopped else []
        else:
            gk_refused = new_refusals(n2, 10)
        c.check("a process in the running gale-rx.service's control group: its order is accepted, with a confirm "
                "phrase (the sender is the test, not gale-rx's code)",
                accepted and cgroup_v2_path_of(own_cg) == cg,
                reply=shown_reply(rep), sender_cgroup=own_cg, control_group=cg,
                gale_key_refused=[x.get("reason") for x in gk_refused])
        c.check("a process in the running gale-rx.service's control group: gale-key refused no order from it",
                not gk_refused, refused=[x.get("reason") for x in gk_refused])
        if not red:
            # Green only (d90913f^ has no such event): found late, after gale-rx started, before the reply. Once.
            found = [i for i, (e, _f) in enumerate(events1) if e == "controller-found"]
            c.check("gale-key logged controller-found after gale-rx.service started, before the reply to the order "
                    "from its control group", accepted and len(found) == 1 and found[0] >= events0,
                    accepted=accepted, events_before_start=events0, found_at=found, events_at_reply=len(events1))
        if red and not accepted and gk_refused:
            c.result(CGROUP_RED_LINE, reasons=[x.get("reason") for x in gk_refused], reply=shown_reply(rep))
        c.note("gale-key's events after gale-rx.service started", events=[e for e, _f in gale_key_events()][-20:])
        if red and not accepted:
            time.sleep(RED_AGAIN_S)
            own2, again, err2 = sender.order()
            c.note(f"red: the order from gale-rx.service's control group again, {RED_AGAIN_S:g} s later",
                   reply=shown_reply(again), error=err2, sender_cgroup=own2)
    finally:
        code = sender.close()
    c.note("the sender ended", exit=code, pid_gone=not os.path.exists(f"/proc/{sender.pid}"))

    now = unit_show(GALE_KEY_UNIT, "MainPID", "InvocationID", "NRestarts")
    c.check("gale-key was not restarted (MainPID, InvocationID, NRestarts)", now == ident, before=ident, after=now)
    st = ask_unix(KEY_SOCK, {"cmd": "status"})
    c.check("gale-key's status: the control group is found", st.get("controller_cgroup") == "resolved",
            controller_cgroup=st.get("controller_cgroup"), why_not=st.get("why_not"))
    rx1 = unit_show(CONTROLLER_UNIT, *RX_IDENT)
    main_cg1 = proc_cgroup(rx1.get("MainPID"))
    c.check("gale-rx.service was not stopped, restarted or altered by the sender's move (MainPID, InvocationID, "
            "NRestarts, ActiveState, ControlGroup; its MainPID still in its group)",
            rx1 == rx0 and rx1.get("ActiveState") == "active" and main_cg1 == cg, before=rx0, after=rx1,
            main_pid_cgroup=main_cg1)

    # -- 6 and 7: with gale-rx.service running, a program that is not the controller is still refused; nothing keyed --
    return still_refused(c, unit, why, last_key_ns, user_bad)


def cgroup_v2_path_of(text):
    """The path of the one "0::" line of a /proc/<pid>/cgroup text, or None (as gale-key's cgroup_v2_path)."""
    got = [ln[3:] for ln in (text or "").split("\n") if ln.startswith("0::")]
    return got[0] if len(got) == 1 else None


def main():
    share = sys.argv[sys.argv.index("--share") + 1] if "--share" in sys.argv else "/mnt/share"
    c = Checks(os.path.join(share, "result.jsonl"))
    try:
        conf = json.load(open(os.path.join(share, "run.json"), encoding="utf-8"))
        sender = conf.get("sender", SENDER_CORE)
        if sender not in (SENDER_CORE, SENDER_CGROUP):
            raise CannotRun(f"run.json names an unknown sender {sender!r}")
        if sender == SENDER_CGROUP:
            c.prefix = CGROUP_PREFIX
        c.hosts = read_hosts(share, conf["hosts"])
        c.secrets = [h["addr"] for h in c.hosts]
        return body(c, share, conf)
    except CannotRun as e:
        c.note("cannot run", reason=str(e))
        return EXIT_CANNOT
    except Exception as e:  # noqa: BLE001 - a driver error is never a pass
        c.note("cannot run", reason=f"{type(e).__name__}: {e}")  # an address in it is blanked by Checks._write
        return EXIT_CANNOT


if __name__ == "__main__":
    sys.exit(main())
