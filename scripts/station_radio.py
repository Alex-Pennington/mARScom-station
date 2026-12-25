#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""The radio side of a station whose transmitter is on this computer by USB, and its LDG tuner daemon, for
scripts/install.sh (stage 8; docs/install-from-scratch.md, section 8).

  station_radio.py radio DIR STATE TREE   gale-rx and gale-key for the operator's radio (tools/radio_install.py),
                                          the RAM outbox and the health settings. gale-key is left disabled
  station_radio.py tuner DIR STATE TREE   the tuner daemon's configuration, port rule and user unit
  station_radio.py core-unit - STATE TREE core-unit in gale-rx.conf, so that the controller serves the message core
  station_radio.py code - STATE TREE      the program files of an installed USB radio side, from TREE; no setting
  station_radio.py transmitter DIR STATE TREE   exit 0 when the values name a transmitter this script installs

TREE holds the controller's files (tools/, plans/). Output is kinds and counts only, never a value.
Exit: 0 nothing to restart; 10 restart the units; 11 (radio) the radio's USB ports or sound card are not there,
nothing of the radio side was installed; 1 failed; 2 refused."""
import contextlib
import fcntl
import getpass
import io
import json
import os
import pwd
import re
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


def radio(files, values_dir, host):
    if "health/idle-cpu.json" in files:
        json.loads(files["health/idle-cpu.json"])
        host.owned("health settings", "idle-cpu", IDLE_CPU, files["health/idle-cpu.json"])
        print("  health settings: installed (no sampler of this version reads them)")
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
    print("  the decoders are not built: manual")
    return RESTART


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


def code(host):
    """Bring the installed copies of the controller's and gale-key's program files to TREE's. Only files that a
    radio side of radio_install.py has; no setting, unit, record or state, and no service is touched."""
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
    print(f"  radio: controller program files {'updated' if changed else 'already there'}")
    return RESTART if changed else DONE


def main(argv):
    if len(argv) != 4 or argv[0] not in ("radio", "tuner", "core-unit", "code", "transmitter"):
        print("usage: station_radio.py radio|tuner|core-unit|code|transmitter DIR STATE TREE", file=sys.stderr)
        return REFUSED
    try:
        if argv[0] == "core-unit":
            return core_unit(Host(argv[2], argv[3]))
        if argv[0] == "code":
            return code(Host(argv[2], argv[3]))
        files = sv.read_values(argv[1])
        if argv[0] == "transmitter":
            return 0 if transmit_row(files) else 3
        sv.check(files)
        host = Host(argv[2], argv[3])
        return radio(files, argv[1], host) if argv[0] == "radio" else tuner(files, host)
    except sv.Refused as e:
        print(f"  {e}")
        return REFUSED
    except Exception as e:  # noqa: BLE001  never the message: it can hold a value
        print(f"  the {argv[0]} step failed: {type(e).__name__}")
        return FAILED


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
