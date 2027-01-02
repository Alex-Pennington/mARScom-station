#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""The radio side of a station whose transmitter is on this computer by USB, and its LDG tuner daemon, for
scripts/install.sh (stage 8; docs/install-from-scratch.md, section 8).

  station_radio.py radio DIR STATE TREE   gale-rx and gale-key for the operator's radio (tools/radio_install.py),
                                          and the RAM outbox. gale-key is left disabled
  station_radio.py tuner DIR STATE TREE   the tuner daemon's configuration, port rule and user unit
  station_radio.py health DIR STATE TREE  the limits of the idle CPU notice
  station_radio.py core-unit - STATE TREE core-unit in gale-rx.conf, so that the controller serves the message core
  station_radio.py code - STATE TREE      the program files of an installed USB radio side, from TREE; no setting
  station_radio.py transmitter DIR STATE TREE   exit 0 when the values name a transmitter this script installs
  station_radio.py head DIR STATE TREE    exit 0 when the values' transmitter is on a Raspberry Pi, else 3
  station_radio.py pi - STATE TREE        read only: does the Pi take this station's key

A transmitter on a Raspberry Pi (driver draws-unit): `radio` installs this computer's side only and never
changes the Pi. DRAWS_SRC names the checkout of the helpers (the core repository's stations/draws-pi).

TREE holds the controller's files (tools/, plans/). Output is kinds and counts only, never a value.
Exit: 0 nothing to restart; 10 restart the units; 11 (radio) the radio's USB ports or sound card are not there,
nothing of the radio side was installed; 1 failed; 2 refused."""
import contextlib
import fcntl
import getpass
import grp
import io
import json
import os
import pwd
import re
import socket
import subprocess
import sys
import time

import station_values as sv

USER_UNITS = ".config/systemd/user"
TUNER_CONF = ".config/greybeard-ale/ldg-tuner.conf"
TUNER_STATE = ".local/state/greybeard-ale/tuner"
TUNER_RULES = "/etc/udev/rules.d/99-greybeard-tuner.rules"
IDLE_CPU = ".config/greybeard-ale/idle-cpu.json"
SCU17_RULES = "/etc/udev/rules.d/99-greybeard-scu17-ports.rules"  # scripts/install_gale_key.sh: starts gale-key
MOUNT = "ram/run-greybeard-tx.mount"
MOUNT_UNIT = "run-greybeard-tx.mount"
TX_DIR = "/run/greybeard/tx"
SCU17 = ("10c4", "ea70")
CORE_UNIT = "appliance-core.service"  # the user unit of the message core
CONF_LOCK_WAIT_S = 10.0  # docs/station-controller.md, "The lock on gale-rx.conf"
DONE, RESTART, ABSENT, FAILED, REFUSED = 0, 10, 11, 1, 2
UPSTREAM = ".config/draws-station/upstream.env"
KNOWN_HOSTS = ".config/draws-station/pi_known_hosts"
SSH_KEY = ".ssh/id_ed25519"
KEY_COMMENT = "marscom-station"
RTP_ENV = "/etc/draws-station/rtp.env"
UNIT_SPOOL = f"{TX_DIR}/unit-tx"
HEAD_HELPERS = ("draws-send", "draws-pull", "draws-chanload")
HEAD_SOURCES = (*(f"bin/{n}" for n in (*HEAD_HELPERS, "draws-rtp")), "config/rtp.env",
                "config/draws-rtp-sysctl.conf", "config/snd-aloop.conf", "config/snd-aloop.modules-load",
                "systemd/draws-rtprecv.service")


class Host:
    """Where the changes go. root: a test root (direct writes, no sudo, no command run)."""

    def __init__(self, state_dir, tree, root="", home=None, user=None, hooks=None):
        sys.path.insert(0, os.path.join(tree, "tools"))
        import radio_install
        self.ri = radio_install
        self.state_dir, self.tree, self.root, self.hooks = state_dir, tree, root, hooks or {}
        self.user = user or getpass.getuser()
        self.home = home or os.path.expanduser("~")
        self.system = radio_install.System(root, self.hooks.get("udev_props"), self.hooks.get("run"))
        self.runner = self.hooks.get("runner") or radio_install.default_runner

    def plan(self):
        return self.ri.Plan(self.root, self.user, self.home, self.root, self.runner, self.hooks.get("owner_of"))

    def apply(self, plan):
        """True when a change was made."""
        plan.check()
        work = os.path.join(self.state_dir, "radio.work")
        os.makedirs(work, mode=0o700, exist_ok=True)
        return any(c["action"] != "unchanged" and plan.ops[i]["kind"] != "cmd" for i, c in enumerate(plan.apply(work)))

    def path(self, p):
        return self.root + p

    def owned(self, kind, key, rel, text):
        """A private file of the station user's: kept when the operator changed it later."""
        state = sv.State(self.state_dir)
        dest = self.path(os.path.join(self.home, rel))
        what = state.apply(kind, key, lambda: sv.read_text(dest), lambda: sv.write_private(dest, text), text)
        state.done()
        return what == "set"


def transmit_row(files):
    """The radio table's one transmitter on this computer (driver gale-rx, keyed by gale-key), or None."""
    try:
        rows = [r for r in json.loads(files.get("radios.json", "{}"))["radios"] if r.get("transmit")]
        if len(rows) == 1 and rows[0]["driver"] == "gale-rx" and rows[0]["ptt"] == "gale-key":
            return rows[0]
    except (ValueError, KeyError, TypeError, AttributeError):
        pass
    return None


def key_conf(files):
    return sv.key_values(files.get("gale-key.conf", ""), "gale-key.conf")


def scu17_ports(host):
    """(CAT, PTT) by-id links of the one CP2105 with the SCU-17's USB identity, else (None, None)."""
    found = {}
    for p in host.system.by_id_ports():
        props = host.system.udev_props(p)
        if (props.get("ID_VENDOR_ID"), props.get("ID_MODEL_ID")) == SCU17:
            found.setdefault(props.get("ID_SERIAL_SHORT"), {})[props.get("ID_USB_INTERFACE_NUM")] = p
    pairs = [v for v in found.values() if "00" in v and "01" in v]
    return (pairs[0]["00"], pairs[0]["01"]) if len(pairs) == 1 else (None, None)


def port_hints(host, row, conf):
    """The ports the operator's values name (by-id links), else the SCU-17's; None: radio_install.py chooses."""
    scu = scu17_ports(host)
    out = []
    for key, name, found in (("cat_port", "cat-port", scu[0]), ("ptt_port", "ptt-port", scu[1])):
        given = row.get(key) or conf.get(name)
        out.append(given if given and given.startswith(host.ri.BY_ID) else found)
    return out


def mask(host, text):
    text = re.sub(r"/dev/\S+", "<port>", str(text))
    return text.replace(host.home, "~")


def tx_mount(host, files):
    """The operator's RAM outbox unit with this user's uid and gid, checked; None when there is none."""
    text = files.get(MOUNT)
    if text is None:
        return None
    pw = pwd.getpwnam(host.user) if not host.root else None
    uid, gid = (pw.pw_uid, pw.pw_gid) if pw else (1000, 1000)
    text = re.sub(r"\buid=[0-9]+", f"uid={uid}", re.sub(r"\bgid=[0-9]+", f"gid={gid}", text))
    import fresh_station
    problems = fresh_station.tx_mount_problems(text.encode())
    if problems:
        raise sv.Refused("; ".join(problems))
    return text


def run_radio_install(host, argv):
    """(exit code, result object). Its own messages are dropped: they name ports."""
    out = io.StringIO()
    hooks = {k: v for k, v in host.hooks.items() if k != "geteuid"}
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        code = host.ri.main(argv + ["--json"], hooks)
    return code, json.loads(out.getvalue())


# ---- a transmitter on a Raspberry Pi: this computer's side ----------------------------------------------------

def pinned_env(text, home):
    """The operator's settings, then the options that come first on ssh's command line: the pinned host key file,
    no trust on first use, this station's key. The operator's own options follow."""
    return (text.rstrip("\n") + "\n\n# scripts/install.sh: ssh takes the first value of an option.\n"
            f'DRAWS_PI_SSH_OPTS="-o UserKnownHostsFile={home}/{KNOWN_HOSTS} -o GlobalKnownHostsFile=/dev/null '
            f'-o StrictHostKeyChecking=yes -o UpdateHostKeys=no -i {home}/{SSH_KEY} ${{DRAWS_PI_SSH_OPTS:-}}"\n')


def pi_address(upstream):
    """DRAWS_PI_HOST's host part as an address, or None (not written out, or the name does not resolve now)."""
    found = re.findall(r"""(?m)^\s*(?:export\s+)?DRAWS_PI_HOST=["']?([^"'\s#]+)""", upstream)
    if not found:
        return None
    try:
        return socket.getaddrinfo(found[-1].rsplit("@", 1)[-1], None, socket.AF_INET)[0][4][0]
    except (OSError, UnicodeError):
        return None


def route_dev(host, address):
    """The interface the route to the address leaves by."""
    if "route_dev" in host.hooks:
        return host.hooks["route_dev"](address)
    if host.root or not address:
        return None
    try:
        out = host.runner(["ip", "-o", "route", "get", address])[1]
    except (OSError, subprocess.SubprocessError):
        return None
    found = re.search(r"\bdev (\S+)", out)
    return found.group(1) if found else None


def wired_port(host, address):
    """This station's wired port to the Pi: the route's, when it is a wired Ethernet port; else the only one, or
    the only one with a link. "" when it cannot be told."""
    top = host.path("/sys/class/net")

    def attr(name, rel):
        try:
            return (sv.read_text(os.path.join(top, name, rel)) or "").strip()
        except OSError:  # the kernel refuses some reads while a port is down
            return ""
    wired = [n for n in (sorted(os.listdir(top)) if os.path.isdir(top) else [])
             if os.path.exists(os.path.join(top, n, "device")) and attr(n, "type") == "1"
             and not any(os.path.exists(os.path.join(top, n, w)) for w in ("wireless", "phy80211"))]
    dev = route_dev(host, address)
    if dev in wired:
        return dev
    if len(wired) == 1:
        return wired[0]
    up = [n for n in wired if attr(n, "carrier") == "1"]
    return up[0] if len(up) == 1 else ""


def root_file(host, kind, key, dest, text):
    """A root-owned file from the values: kept when the operator changed it later."""
    state = sv.State(host.state_dir)

    def write():
        plan = host.plan()
        plan.file(dest, text.encode(), 0o644)
        host.apply(plan)
    state.apply(kind, key, lambda: sv.read_text(host.path(dest)), write, text)
    state.done()


def station_key(host):
    """This station's SSH key pair, made when there is none. The private key is never read here."""
    key = host.path(os.path.join(host.home, SSH_KEY))
    if os.path.exists(key):
        return False
    os.makedirs(os.path.dirname(key), mode=0o700, exist_ok=True)
    made = subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", KEY_COMMENT, "-f", key],
                          capture_output=True, stdin=subprocess.DEVNULL)
    if made.returncode != 0:
        raise sv.Refused("the station's SSH key could not be made")
    return True


def public_line(host):
    """The public key line, its comment replaced (it can name a user and a host)."""
    words = (sv.read_text(host.path(os.path.join(host.home, SSH_KEY + ".pub"))) or "").split()
    return f"{words[0]} {words[1]} {KEY_COMMENT}" if len(words) >= 2 else None


def head_conf(old):
    """gale-rx.conf for a radio head: radio = none goes, the three settings are added where there is none."""
    kept = [ln for ln in old.splitlines() if ln.split("#", 1)[0].partition("=")[0].strip().lower() != "radio"]
    have = {ln.split("#", 1)[0].partition("=")[0].strip().lower() for ln in kept if "=" in ln.split("#", 1)[0]}
    for k, v in (("draws-ssh-hold", "yes"), ("unit-spool", UNIT_SPOOL), ("audio-card", "Draws857")):
        if k not in have:
            kept.append(f"{k} = {v}")
    return "".join(f"{ln}\n" for ln in kept)


def head_unit(host, group, uid):
    return f"""[Unit]
Description=gale-rx: the station controller (scripts/install.sh; the transmitter is on a Raspberry Pi)
After=local-fs.target sound.target network-online.target draws-rtprecv.service
Wants=network-online.target draws-rtprecv.service
RequiresMountsFor={TX_DIR}
StartLimitIntervalSec=600
StartLimitBurst=5

[Service]
User={host.user}
Group={group}
SupplementaryGroups=audio
RuntimeDirectory=gale-rx
RuntimeDirectoryMode=0700
Environment=HOME={host.home} LANG=C.UTF-8
Environment=GALE_RX_CONTROL_SOCKET={sv.CONTROL_SOCKET}
Environment=XDG_RUNTIME_DIR=/run/user/{uid}
Environment=DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/{uid}/bus
ExecStart=/usr/bin/python3 -I {host.tree}/tools/gale_rx.py run
Restart=on-failure
RestartSec=30
RestartPreventExitStatus=2
TimeoutStopSec=20
NoNewPrivileges=yes

[Install]
WantedBy=multi-user.target
"""


def default_mount(uid, gid):
    return ("[Unit]\nDescription=RAM outbox for the station's bursts (scripts/install.sh)\n\n[Mount]\nWhat=tmpfs\n"
            f"Where={TX_DIR}\nType=tmpfs\nOptions=size=256M,mode=0700,uid={uid},gid={gid},nosuid,nodev,noexec\n\n"
            "[Install]\nWantedBy=multi-user.target\n")


def radio_data(host, files, table):
    """{name: bytes} of the data files the table's other radios name."""
    out = {}
    for n in sorted({r["driver_file"] for r in table["radios"] if r.get("driver_file")}):
        if os.path.basename(n) != n:
            raise sv.Refused("radios.json names a data file that is not a plain name")
        text = files.get(f"radios/{n}")
        if text is None:
            text = sv.read_text(os.path.join(host.tree, "plans", "radios", n))
        if text is None:
            raise sv.Refused("radios.json names a data file that is in neither radios/ beside it nor plans/radios/")
        out[n] = text.encode()
    return out


def try_root(host, argv):
    """A root command whose failure does not stop the install. False when it failed."""
    if host.root:
        return True
    try:
        return host.runner(["sudo", "-n", *argv])[0] == 0
    except (OSError, subprocess.SubprocessError):
        return False


def radio_head_side(files, host, src):
    sv.check_head(files)
    missing = [p for p in HEAD_SOURCES if not os.path.isfile(os.path.join(src, p))]
    if missing:
        raise sv.Refused(f"the DRAWS helpers' sources are not complete ({len(missing)} missing)")

    def source(rel):
        with open(os.path.join(src, rel), "rb") as f:
            return f.read()
    if host.root:
        uid, gid, group = 1000, 1000, host.user
    else:
        pw = pwd.getpwnam(host.user)
        uid, gid, group = pw.pw_uid, pw.pw_gid, grp.getgrgid(pw.pw_gid).gr_name
    table = json.loads(files["radios.json"])
    data = radio_data(host, files, table)
    work = os.path.join(host.state_dir, "radio.work")
    os.makedirs(work, mode=0o700, exist_ok=True)
    host.ri.validate_table(table, None, work, data)
    mount = tx_mount(host, files) or default_mount(uid, gid)
    sv.write_private(os.path.join(host.state_dir, "radio-side.started"),
                     "scripts/install.sh installs the radio side of this station.\n")
    sv.write_private(os.path.join(host.state_dir, "radio-head"),
                     "The transmitter of this station is on a Raspberry Pi (scripts/install.sh).\n")

    made = station_key(host)
    host.owned("Pi host keys", "known", KNOWN_HOSTS, files["draws/pi_known_hosts"])
    host.owned("Pi login settings", "upstream", UPSTREAM, pinned_env(files["draws/upstream.env"], host.home))
    port = wired_port(host, pi_address(files["draws/upstream.env"]))
    rtp = source("config/rtp.env").decode()
    rtp, found = re.subn(r"(?m)^RTP_IFACE=.*$", f"RTP_IFACE={port}", rtp)
    if not found:
        rtp += f"RTP_IFACE={port}\n"

    plan = host.plan()
    for n in HEAD_HELPERS:
        plan.file(f"{host.home}/.local/bin/{n}", source(f"bin/{n}"), 0o755, root_owned=False)
    plan.file("/usr/local/bin/draws-rtp", source("bin/draws-rtp"), 0o755)
    plan.file("/etc/modprobe.d/draws-snd-aloop.conf", source("config/snd-aloop.conf"), 0o644)
    plan.file("/etc/modules-load.d/draws-snd-aloop.conf", source("config/snd-aloop.modules-load"), 0o644)
    plan.file("/etc/sysctl.d/60-draws-rtp.conf", source("config/draws-rtp-sysctl.conf"), 0o644)
    plan.file(f"{host.ri.UNITS}/draws-rtprecv.service", source("systemd/draws-rtprecv.service"), 0o644)
    plan.file(f"{host.ri.UNITS}/{MOUNT_UNIT}", mount.encode(), 0o644)
    for n, text in data.items():
        plan.file(f"{host.ri.ETC}/radios/{n}", text, 0o644)
    host.apply(plan)
    root_file(host, "stream settings", "rtp", RTP_ENV, rtp)
    root_file(host, "radio table", "radios", f"{host.ri.ETC}/radios.json", files["radios.json"])

    conf = sv.read_text(host.path(os.path.join(host.home, host.ri.RX_CONF))) or ""
    plan = host.plan()
    plan.file(f"{host.home}/{host.ri.RX_CONF}", head_conf(conf).encode(), 0o600, root_owned=False)
    plan.file(f"{host.ri.UNITS}/gale-rx.service", head_unit(host, group, uid).encode(), 0o644)
    plan.cmd(["systemctl", "daemon-reload"])
    plan.cmd(["systemctl", "enable", "--now", MOUNT_UNIT])
    plan.cmd(["systemctl", "enable", "gale-rx.service"])
    plan.cmd(["systemctl", "enable", "draws-rtprecv.service"])
    host.apply(plan)
    loop = try_root(host, ["modprobe", "snd-aloop"])
    buffer = try_root(host, ["sysctl", "-q", "-p", "/etc/sysctl.d/60-draws-rtp.conf"])
    try_root(host, ["systemctl", "restart", "draws-rtprecv.service"])

    print(f"  radio: the transmitter is on a Pi. This computer's side is installed; radio table rows: "
          f"{len(table['radios'])}; station SSH key: {'made' if made else 'already there'}")
    if not port:
        print(f"  the wired port could not be told: set RTP_IFACE in {RTP_ENV}, then restart draws-rtprecv and gale-rx")
    if not loop:
        print("  the loopback sound card did not load: restart the computer")
    if not buffer:
        print("  the network buffer setting did not load: restart the computer")
    print("  no gale-key: the Pi keys. Stage 9 installs the live decoders of this radio")
    return RESTART


def pi(host, env=None):
    """Read only: one `true` on the Pi, over the settings the controller uses."""
    code, _out, err = sv.ssh_unit(host.path(os.path.join(host.home, UPSTREAM)), "true", env)
    if code == 0:
        print("  Pi: it answers and takes this station's key")
        return DONE
    if code is not None and "Host key verification failed" in err:
        print("  Pi: its host key is not the one in draws/pi_known_hosts. No login. Check that file against the Pi.")
        return DONE
    if code is not None and "Permission denied" in err:
        print("  Pi: it answers, and does not take this station's key yet. Add this line to ~/.ssh/authorized_keys "
              "of the\n  login user on the Pi:")
    elif code is not None and any(s in err for s in ("kex_exchange_identification", "Connection reset by",
                                                     "Not allowed at this time")):
        # OpenSSH 9.8 or later: PerSourcePenalties drops this computer for a while after refused logins.
        print("  Pi: it answers, and refuses the connection for the moment (a Pi does that for some minutes after "
              "refused\n  logins). Its lock was not checked. Run the script again later. When this station's key is "
              "not on the\n  Pi yet, add this line to ~/.ssh/authorized_keys of the login user on the Pi:")
    else:
        print("  Pi: it does not answer (switched off, or not on the network). The install is complete: switch it "
              "on.\n  Its lock was not checked. When this station's key is not on the Pi yet, add this line to\n"
              "  ~/.ssh/authorized_keys of the login user on the Pi:")
    line = public_line(host)
    print(f"  {line}" if line else "  (the public key file of this station is not there)")
    return DONE


def radio(files, values_dir, host):
    if sv.head_row(files.get("radios.json", "{}")):
        return radio_head_side(files, host, os.environ.get("DRAWS_SRC", ""))
    row = transmit_row(files)
    if row is None:
        print("  radio: the values name no transmitter on this computer keyed by gale-key: not installed")
        return DONE
    if os.path.lexists(host.path(SCU17_RULES)):
        raise sv.Refused("a port rule of scripts/install_gale_key.sh is here and starts gale-key at a plug-in: "
                         "the radio side is not installed")
    conf = key_conf(files)
    line = conf.get("ptt-line") or sv.key_values(files.get("core-settings.conf", ""), "core-settings.conf").get("ptt-line")
    mount = tx_mount(host, files)
    cat, ptt = port_hints(host, row, conf)
    try:
        cat, ptt = host.ri.choose_ports(host.system, cat, ptt, True)
        card = host.ri.choose_card(host.system, conf.get("audio-card"))
    except host.ri.NotFound:
        print("  radio: its USB serial ports or sound card are not there. Nothing of the radio side was installed,\n"
              "  and the controller stays with no radio. Connect the radio's USB cable and run again.")
        return ABSENT
    except host.ri.Refused as e:
        raise sv.Refused(mask(host, e)) from None
    if not host.root:
        # The port rule takes effect at the next plug-in: give the user the CAT port now. This opens nothing.
        rc, _o, _e = host.runner(["sudo", "-n", "setfacl", "-m", f"u:{host.user}:rw", os.path.realpath(cat)])
        if rc != 0:
            raise sv.Refused("the CAT port's access could not be set")
    argv = ["--radio", row["driver_file"][:-5], "--ptt-line", line.lower(), "--table",
            os.path.join(values_dir, "radios.json"), "--cat-port", cat, "--ptt-port", ptt, "--audio-card", card,
            "--user", host.user]
    if mount:
        argv += ["--outbox", TX_DIR]
    if host.root:
        argv += ["--root", host.root, "--home", host.home]
    if host.root or host.runner(["systemctl", "is-enabled", "-q", "gale-key.service"])[0] != 0:
        argv.append("--no-keying-start")
    os.makedirs(host.state_dir, exist_ok=True)
    started = os.path.join(host.state_dir, "radio-side.started")
    sv.write_private(started, "scripts/install.sh installs the radio side of this station.\n")
    silent = False
    code, res = run_radio_install(host, argv)
    if code == host.ri.EXIT_NOTFOUND and str(res.get("error", "")).startswith("no radio answered"):
        silent = True
        code, res = run_radio_install(host, argv + ["--no-radio-check"])
    if code:
        if code in (host.ri.EXIT_REFUSED, host.ri.EXIT_NOTFOUND):
            os.unlink(started)
        print(f"  radio_install.py: {mask(host, res.get('error', ''))}")
        return FAILED if code == host.ri.EXIT_FAILED else REFUSED
    for w in res["warnings"]:
        if "scu17-serial" in w:
            print(f"  {mask(host, w)}")
    plan = host.plan()
    if mount:
        plan.file(f"{host.ri.UNITS}/{MOUNT_UNIT}", mount.encode(), 0o644)
        for unit in ("gale-rx", "gale-key"):
            plan.file(f"{host.ri.UNITS}/{unit}.service.d/greybeard-tx.conf",
                      f"[Unit]\nRequiresMountsFor={TX_DIR}\n".encode(), 0o644)
        plan.cmd(["systemctl", "daemon-reload"])
        plan.cmd(["systemctl", "enable", "--now", MOUNT_UNIT])
        host.apply(plan)
    rows = json.loads(files["radios.json"])["radios"]
    print(f"  radio: controller and keying service installed; radio table rows: {len(rows)}, "
          f"receive only: {sum(1 for r in rows if not r.get('transmit'))}; RAM outbox: {'yes' if mount else 'no'}")
    if silent:
        print("  THE RADIO DOES NOT ANSWER (switched off?). The radio side is installed: switch the radio on.")
    return RESTART


def health(files, host):
    """The limits of the idle CPU notice, for the sampler of scripts/install.sh. A file that the operator
    changed is kept. No radio setup is part of it."""
    if "health/idle-cpu.json" in files:
        host.owned("health settings", "idle-cpu", IDLE_CPU, files["health/idle-cpu.json"])
    return DONE


def tuner_conf(files):
    """The operator's ldg-tuner.conf: the adapter's identity is taken, the rest is this station's."""
    kv = sv.key_values(files["ldg-tuner.conf"], "ldg-tuner.conf")
    return {k: kv[k] for k in ("port", "usb-vendor", "usb-product", "usb-serial", "poll-s") if kv.get(k)}


def tuner_rule(kv, user):
    name = kv["port"].rsplit("/", 1)[1]
    if kv.get("usb-serial") and "/by-id/" in kv["port"]:
        match = f'ENV{{ID_SERIAL_SHORT}}=="{kv["usb-serial"]}"'
    else:
        path = re.sub(r"-port[0-9]+$", "", name).replace("-usbv2-", "-usb-")  # udev links both; ID_PATH says usb
        match = f'ENV{{ID_PATH}}=="{path}"'
    return ("# The LDG tuner's adapter (scripts/install.sh, docs/ldg-tuner.md section 6).\n"
            f'ACTION!="remove", SUBSYSTEM=="tty", ENV{{ID_VENDOR_ID}}=="{kv["usb-vendor"]}", '
            f'ENV{{ID_MODEL_ID}}=="{kv["usb-product"]}", {match}, ENV{{ID_MM_DEVICE_IGNORE}}="1", '
            f'RUN+="/usr/bin/setfacl -m u:{user}:rw $devnode"\n')


def tuner_unit(host):
    return ("[Unit]\nDescription=ldg-tuner: the LDG AT-200PC daemon (scripts/install.sh)\n\n"
            f"[Service]\nExecStart=/usr/bin/python3 -I {host.tree}/tools/ldg_tuner.py --conf "
            f"{host.home}/{TUNER_CONF} serve\n"
            # A killed daemon leaves its socket, and the controller takes a socket for a fitted tuner.
            "ExecStopPost=-/bin/rm -f %t/ldg-tuner/control.sock\nRestart=on-failure\nRestartSec=30\nNoNewPrivileges=yes\n\n"
            "[Install]\nWantedBy=default.target\n")


def radio_ports(host, files):
    """The radio's own (CAT, PTT): the installed table's, else what the values and the system give."""
    try:
        with open(host.path(f"{host.ri.ETC}/radios.json"), encoding="utf-8") as f:
            row = next(r for r in json.load(f)["radios"] if r.get("transmit"))
    except (OSError, ValueError, KeyError, TypeError, StopIteration):
        row = transmit_row(files) or {}
    return port_hints(host, row, key_conf(files))


def tuner(files, host):
    if "ldg-tuner.conf" not in files:
        print("  tuner: no ldg-tuner.conf in the values: manual")
        return DONE
    kv = tuner_conf(files)
    cat, ptt = radio_ports(host, files)
    real = os.path.realpath(host.path(kv["port"]))
    if any(p and os.path.realpath(host.path(p)) == real for p in (cat, ptt)):
        raise sv.Refused("ldg-tuner.conf: the tuner's port is one of the radio's ports")
    text = "".join(f"{k} = {v}\n" for k, v in kv.items())
    # The keyed probe reads the CAT port's locks and never opens it. Without it the probe says keyed.
    if cat:
        text += f"cat-port = {cat}\n"
    text += (f"log = {host.home}/{TUNER_STATE}/ldg-tuner.jsonl\n"
             f"memories = {host.home}/{TUNER_STATE}/memories.json\n")
    changed = host.owned("tuner settings", "conf", TUNER_CONF, text)
    plan = host.plan()
    plan.dir(f"{host.home}/{TUNER_STATE}", 0o700, root_owned=False)
    plan.file(TUNER_RULES, tuner_rule(kv, host.user).encode(), 0o644)
    plan.file(f"{host.home}/{USER_UNITS}/ldg-tuner.service", tuner_unit(host).encode(), 0o644, root_owned=False)
    present = os.path.exists(host.path(kv["port"]))
    changed = host.apply(plan) or changed
    if changed and present and not host.root:
        host.runner(["sudo", "-n", "setfacl", "-m", f"u:{host.user}:rw", real])  # opens nothing
    print(f"  tuner: daemon installed; its adapter is {'there' if present else 'not there (off or unplugged)'}")
    print("  with a tuner daemon, a tuner that does not answer makes the controller refuse every transmit")
    return RESTART if changed else DONE


def core_unit(host, wait_s=CONF_LOCK_WAIT_S):
    """Add core-unit to gale-rx.conf where it names none, under the lock on the file's directory
    (docs/station-controller.md, "core-unit"). Another core-unit, or a core-cgroup, is left as it is."""
    path = host.path(os.path.join(host.home, host.ri.RX_CONF))
    if not os.path.isfile(path):
        return DONE
    fd = os.open(os.path.dirname(path), os.O_RDONLY | os.O_DIRECTORY)
    try:
        end = time.monotonic() + wait_s
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= end:
                    print("  gale-rx.conf is locked by another installer: core-unit is not set. Run again")
                    return FAILED
                time.sleep(0.1)
        lines = sv.read_text(path).splitlines()
        pairs = [ln.split("#", 1)[0].partition("=") for ln in lines]
        have = {k.strip().lower(): v.strip() for k, sep, v in pairs if sep}
        if have.get("core-unit") or have.get("core-cgroup"):
            return DONE
        lines = [ln for ln, (k, sep, _v) in zip(lines, pairs) if not (sep and k.strip().lower() == "core-unit")]
        sv.write_private(path + ".new", "".join(f"{ln}\n" for ln in [*lines, f"core-unit = {CORE_UNIT}"]))
        os.replace(path + ".new", path)
    finally:
        os.close(fd)
    print("  gale-rx.conf: core-unit is set, so that the controller serves the message core")
    return RESTART


def rx_unit(host):
    """Bring an installed gale-rx.service to the unit radio_install.py writes now; True when it was written. A unit
    that a person changed is kept and named. daemon-reload only: scripts/install.sh restarts the controller."""
    dest = f"{host.ri.UNITS}/gale-rx.service"
    old = sv.read_text(host.path(dest))
    if not old:
        return False
    new = host.ri.rx_unit_update(old)
    if new == old:
        return False
    if new is None:
        print(f"  gale-rx: {dest} is not as this installation wrote it. It is kept as it is, without the new wait\n"
              "  for the radio's sound card at a start of the computer.")
        return False
    plan = host.plan()
    plan.file(dest, new.encode(), 0o644)
    plan.cmd(["systemctl", "daemon-reload"])
    host.apply(plan)
    print(f"  gale-rx: {dest} is brought to this version")
    return True


def code(host):
    """Bring the installed copies of the controller's and gale-key's program files to TREE's, and gale-rx's unit
    (rx_unit). Only files that a radio side of radio_install.py has; no setting, record or state, and no service
    is started, stopped or enabled."""
    lib = f"{host.home}/{host.ri.RX_LIB}"
    if not os.path.isfile(host.path(f"{lib}/gale_rx.py")):
        return DONE
    tools = os.path.join(host.tree, "tools")

    def copies(names, dest, mode, root_owned):
        plan = host.plan()
        for n in names:
            with open(os.path.join(tools, n), "rb") as f:
                plan.file(f"{dest}/{n}", f.read(), mode(n), root_owned=root_owned)
        return host.apply(plan)
    rx = host.ri.RX_MODULES + tuple(n for n in host.ri.RX_OPTIONAL if os.path.exists(os.path.join(tools, n)))
    changed = copies(rx, lib, lambda n: 0o644 if n.endswith(".py") else 0o755, False)
    if os.path.isfile(host.path(f"{host.ri.KEY_LIB}/gale_key.py")):
        if copies(host.ri.KEY_MODULES, host.ri.KEY_LIB, lambda n: 0o755 if n == "gale_key.py" else 0o644, True):
            changed = True
            print("  gale-key: its new code is installed, and it is NOT restarted. Restart it with the radio off or on\n"
                  "  a dummy load: sudo systemctl restart gale-key gale-key-approver")
    # Only a radio on this computer has gale-key: a Pi's head unit is written by radio_head_side.
    if os.path.isfile(host.path(f"{host.ri.KEY_LIB}/gale_key.py")) and rx_unit(host):
        changed = True
    print(f"  radio: controller program files {'updated' if changed else 'already there'}")
    return RESTART if changed else DONE


def card_files(host):
    """The three installed files that name the radio's sound card, as (radio table, its audio row, the controller's
    unit, gale-key.conf, the cards that they name in this order). Raises Refused for a file that the installer did not
    write so."""
    def text(path):
        return sv.read_text(host.path(path)) or ""
    try:
        table = json.loads(text(f"{host.ri.ETC}/radios.json"))
        radio = (transmit_row({"radios.json": json.dumps(table)}) or {}).get("radio")
        rows = [p for p in table.get("patchConnectionsTable") or []
                if p.get("patchPortA") == f"{radio}:data" and str(p.get("patchPortB")).startswith("audio:")]
    except (ValueError, AttributeError):
        radio, rows = None, []
    unit, conf = host.ri.rx_unit_update(text(f"{host.ri.UNITS}/gale-rx.service")), text(f"{host.ri.ETC}/gale-key.conf")
    card = sv.key_values(conf, "gale-key.conf").get("audio-card")
    if unit is None or not radio or len(rows) != 1 or not card:
        raise sv.Refused(BY_HAND)
    in_unit = re.search(r"(?m)^Environment=GALE_RX_AUDIO_CARD=(.*)$", unit).group(1)
    return table, rows[0], unit, conf, (rows[0]["patchPortB"].split(":", 1)[1], in_unit, card)


BY_HAND = ("the files of the installed radio are not in a form that the setup can change, so the sound card is not "
           "changed. Ask the person who supports your station")


def sound_card(host, new, write=True):
    """Give the installed radio another sound card: the patch row of the radio table, the controller's unit and, after
    systemd read that unit, gale-key.conf. Nothing is started, stopped or restarted, and no port is opened.

    It can stop at any point and be done again: a place may name the new card, or a card of the change that stopped.
    Another card is the work of a person, and is refused before the first write. write=False only examines the files.
    A change is complete, and the file of sv.CARD_CHANGE goes, only after all places were read back."""
    table, row, unit, conf, cards = card_files(host)
    earlier = sv.open_card_change(host.state_dir)
    known = {new, *([cards[2]] if earlier is None else earlier)}
    if len(set(cards)) > 1 and not set(cards) <= known:
        raise sv.Refused(BY_HAND)
    if not write:
        return
    row["patchPortB"] = f"audio:{new}"
    unit = unit.replace(f"GALE_RX_AUDIO_CARD={cards[1]}\n", f"GALE_RX_AUDIO_CARD={new}\n")
    unit = unit.replace(f"/proc/asound/{cards[1]}/id", f"/proc/asound/{new}/id")
    unit_path = f"{host.ri.UNITS}/gale-rx.service"
    plan = host.plan()
    plan.file(f"{host.ri.ETC}/radios.json", host.ri.jdump(table), 0o644)  # first: it voids the DUMMY LOAD step
    plan.file(unit_path, unit.encode(), 0o644)
    plan.cmd(["systemctl", "daemon-reload"])
    plan.file(f"{host.ri.ETC}/gale-key.conf",
              re.sub(r"(?m)^audio-card *=.*$", f"audio-card = {new}", conf).encode(), 0o644)
    is_open = os.path.join(host.state_dir, sv.CARD_CHANGE)
    sv.replace_private(is_open, "\n".join(sorted({*known, *cards})) + "\n")
    # Before the unit itself: after a stop the record and the unit differ, and install.sh --verify says so.
    sv.record_file(host.state_dir, unit_path, unit)
    host.apply(plan)
    try:
        agree = set(card_files(host)[-1]) == {new}
    except sv.Refused:
        agree = False
    if not agree:
        raise host.ri.Failed("the installed files do not all name the new sound card")
    os.unlink(is_open)


def main(argv):
    if len(argv) != 4 or argv[0] not in ("radio", "tuner", "core-unit", "code", "transmitter", "head", "pi", "health"):
        print("usage: station_radio.py radio|tuner|core-unit|code|transmitter|head|pi|health DIR STATE TREE", file=sys.stderr)
        return REFUSED
    try:
        if argv[0] == "core-unit":
            return core_unit(Host(argv[2], argv[3]))
        if argv[0] == "code":
            return code(Host(argv[2], argv[3]))
        if argv[0] == "pi":
            return pi(Host(argv[2], argv[3]))
        files = sv.read_values(argv[1])
        if argv[0] == "head":
            return 0 if sv.head_row(files.get("radios.json", "{}")) else 3
        if argv[0] == "transmitter":
            return 0 if transmit_row(files) or sv.head_row(files.get("radios.json", "{}")) else 3
        sv.check(files)
        host = Host(argv[2], argv[3])
        if argv[0] == "radio":
            return radio(files, argv[1], host)
        return tuner(files, host) if argv[0] == "tuner" else health(files, host)
    except sv.Refused as e:
        print(f"  {e}")
        return REFUSED
    except Exception as e:  # noqa: BLE001  never the message: it can hold a value
        print(f"  the {argv[0]} step failed: {type(e).__name__}")
        return FAILED


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
