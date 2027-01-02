#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""The guided setup of a member's station files, for a text terminal and a keyboard (docs/guided-setup.md).

  scripts/guided_setup.py [--dir DIR]

It asks for each value, writes the station files folder DIR (default ~/.config/marscom-station-files) and offers to
run scripts/install.sh --station-files DIR. Run it as the station user.

The checks are those of the installer: station_values.py (read_values, check, built) and radio_install.py --dry-run
--json. It has none of its own. It looks for the radio by reading names and udev properties only. It opens the radio's control port
only through radio_install.py, and only after the person says that the radio is on a dummy load. It writes no transmit marker.
It starts and enables services in one choice only, "Make the station ready to transmit" (Setup.ready), so that they
start with the computer (Alex, 2026-12-29). Before that start it makes sure that radio silence (EMCON) is on, and it
never turns it off: that is the operator's own act. "Stop the transmit programs" (Setup.stop_at_start) stops and
disables them.
Nothing in this file keys. Station Setup (scripts/station_setup.py) adds one choice that does: TEST_TX, after a Y.

Exit: 0 complete, 1 a step failed, 2 refused, 3 the person stopped. Each saved value stays whole in each case."""
import argparse
import contextlib
import csv
import ctypes
import fcntl
import glob
import io
import json
import os
import pwd
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
for _p in (os.path.join(REPO, "tools"), HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import radio_install as ri  # noqa: E402
import station_values as sv  # noqa: E402

DEFAULT_DIR = "~/.config/marscom-station-files"
INSTALL = os.path.join(HERE, "install.sh")
# The tree that install.sh makes (TREE there): this checkout with the files of the modem and link repositories, which
# radio_install.py needs. install.sh deletes and copies this tree, so it must never run from it.
TREE = os.path.expanduser("~/.local/share/marscom-install/station")
# The message rules that the message core has now (docs/services.md, messages.module). null is ACP as written. The names
# of the others are in the table plans/message-rules.json.
with open(os.path.join(REPO, "plans", "message-rules.json"), encoding="utf-8") as _f:
    MODULES = {None: "the ACP message forms as written", **json.load(_f)}
MODULES["ars"] = "the ARS rules"  # the screen name of that service
LOAD, OFF = "load", "off"
STATE = os.path.expanduser("~/.local/state/marscom-install")  # STATE in install.sh
NODE_FORM = "type 0x and 1 to 7 of 0-9 and A-F, from 0x1 to 0xFFFFFFE, for example "
# What a station with a USB radio needs to transmit, in the order of the units. A new installation enables none. gale-key
# starts after gale-rx: it takes no order until systemd names the controller's control group (docs/gale-tx.md).
CONTROLLER, KEYER, APPA = "gale-rx.service", "gale-key.service", "gale-appa-tx.service"
KEYING = {KEYER: "controls the transmit line of the radio",
          "gale-key-approver.service": "records the transmit steps that you do on the station screen",
          APPA: "makes the audio of STANAG 5066 data"}
# The one choice of Station Setup that keys (Alex, 2026-12-30): the bench key and the PTT line step.
TEST_TX = "Test the transmitter into the dummy load"
ENG_MARKER = "/run/greybeard-eng/active"  # the engineering take-over holds the radio (scripts/install_fresh.sh)
ANSWER_TRIES, SETTLE_S, STOP_TRIES = 60, 3, 3
STOP_SIGNALS = (signal.SIGINT, signal.SIGHUP, signal.SIGTERM)
UDEV_RULES = ("/etc/udev/rules.d", "/run/udev/rules.d", "/usr/lib/udev/rules.d", "/lib/udev/rules.d")


class Stop(Exception):
    """The person stops the setup."""


class Leave(Exception):
    """The person leaves one subject with no change."""


class Interrupted(KeyboardInterrupt):
    """Ctrl-C while the installer ran. The installer has ended and has printed its own report."""


class Unconfirmed(Exception):
    """The new files are in place, but the disk did not confirm them."""


WIDTH = 80


def wrap(text):
    """The text with no line longer than WIDTH columns, broken at spaces only. A command line is not broken."""
    out = []
    for line in text.split("\n"):
        indent = line[:len(line) - len(line.lstrip(" "))]
        if len(line) <= WIDTH or line.lstrip().startswith("bash "):
            out.append(line)
        else:
            out += textwrap.wrap(line.lstrip(" "), WIDTH, initial_indent=indent, subsequent_indent=indent,
                                 break_long_words=False, break_on_hyphens=False)
    return "\n".join(out)


# The checks of the installer name files and program words, for the person who edits a file. The setup's own reader
# gets plain words.
PLAIN = ((r" \((STANAG 5066 Annex A), [^)]*\)", r" (\1)"),
         (r" \((?:docs|identity|peer|channels|services|health|draws)/[^)]*\)", ""),
         (r" \(tools/[^)]*\)| \(dial_hz\)", ""),
         (r"appliance\.conf: station is not a call", "this is not a station call"),
         (r"appliance\.conf", "your station values file"),
         (r"services/([a-z0-9-]+)\.json", r"the service file of \1"),
         (r"service table that the controller accepts", "correct service file"),
         (r"(identity|peer|channels)/([a-z0-9-]+)(\.json|/[a-z0-9_]+\.txt)", r"your \1 values of \2"),
         (r"core-channels\.csv", "the channel plan file"),
         (r"book\.csv", "the address book"),
         (r"(gale-key|core-settings)\.conf", "your radio values"),
         (r"radios\.json is empty: there is no radio table", "your files name no radio"),
         (r"radios\.json: ", "your radio values: "),
         (r"radios\.json", "your radio values"),
         (r"ptt-line", "PTT line"),
         (r"dial_hz", "the frequency"))


def plain(text):
    text = str(text)
    for old, new in PLAIN:
        text = re.sub(old, new, text)
    return text


class Screen:
    """The text terminal. A test replaces read and write."""

    def __init__(self, read=input, write=print):
        self.read, self.write = read, write

    def say(self, *text):
        for t in text:
            self.write(wrap(t))

    def ask(self, prompt):
        prompt = wrap(prompt)
        try:
            answer = self.read(f"{prompt}\n> ").strip()
        except EOFError:
            raise Stop from None
        except KeyboardInterrupt:  # one Ctrl+C can be an error of the hand; the second one stops
            self.say("", "To stop, press Ctrl+C again or type stop. To continue, answer the question.")
            try:
                answer = self.read(f"{prompt}\n> ").strip()
            except EOFError:
                raise Stop from None
        if answer == "stop":
            raise Stop
        return answer

    def refused(self, why, do):
        self.say("", f"NOT ACCEPTED: {plain(why)}", f"WHAT TO DO: {do}", "")

    def choose(self, prompt, items, keep="", lines=None):
        """The index of the item that the person selects, or None for Enter when keep says what Enter does.
        Nothing is preselected. lines: the list as it is shown, when it is not one numbered item on each line."""
        while True:
            self.say("", prompt, *(lines or [f"  {i}  {t}" for i, t in enumerate(items, 1)]))
            a = self.ask("Type the number." + (f" Enter: {keep}." if keep else ""))
            if keep and not a:
                return None
            if a.isascii() and a.isdigit() and 1 <= int(a) <= len(items):
                return int(a) - 1
            self.refused("that is not a number in the list.", f"type a number from 1 to {len(items)}, then Enter.")

    def confirm(self, prompt):
        """True only for Y."""
        return self.ask(f"{prompt}\nType Y for yes. Another answer is no.").upper() == "Y"


# ---- the folder ----------------------------------------------------------------------------------------------

def exchange(a, b):
    """Exchange two names in one step (renameat2(2), RENAME_EXCHANGE)."""
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.renameat2(-100, os.fsencode(a), -100, os.fsencode(b), 2) != 0:
        n = ctypes.get_errno()
        raise OSError(n, os.strerror(n))


@contextlib.contextmanager
def private():
    """New files and folders are for this user only, from their first moment. Not for a child process that installs."""
    old = os.umask(0o077)
    try:
        yield
    finally:
        os.umask(old)


@contextlib.contextmanager
def signals_noted():
    """SIGINT, SIGHUP and SIGTERM are put in the list that this gives, and stop nothing here."""
    caught = []
    old = {s: signal.signal(s, lambda n, _frame: caught.append(n)) for s in STOP_SIGNALS}
    try:
        yield caught
    finally:
        for s, handler in old.items():
            signal.signal(s, handler)


def fsync(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def own_list(service):
    """The program has a channel list for this service."""
    return os.path.isfile(os.path.join(REPO, "plans", "channels", f"{service}.json"))


def radio_list(models):
    """The list of the radios, each with its number. Those that can transmit have a line each. The others are in three
    columns, so that the list stays on a screen of 24 lines."""
    out = [f"  {n:>2}  {m['model']}" + ("" if m["tested"] else "  (not tested on a real radio)")
           for n, m in enumerate(models, 1) if m["transmit"]]
    others = [f"{n:>2}  {m['model']}" for n, m in enumerate(models, 1) if not m["transmit"]]
    if others:
        out.append("These radios are not supported to transmit:")
        out += ["  " + "".join(f"{cell:<26}" for cell in others[i:i + 3]).rstrip() for i in range(0, len(others), 3)]
    return out + [f"  {len(models) + 1:>2}  No transmitter: the station only receives"]


def name_key(name):
    """A contact name as the station compares it: capitals, one space between the words."""
    return " ".join(name.upper().split())


def book_rows(files):
    return list(csv.DictReader(io.StringIO(files.get("book.csv", ""))))


def double_names(rows):
    """The names that the address book holds two times or more. The station takes each name one time."""
    keys = [name_key(r["name"]) for r in rows]
    return list(dict.fromkeys(k for k in keys if keys.count(k) > 1))


def count(n):
    return f"{n} station" + ("" if n == 1 else "s")


class Folder:
    """The station files folder. A save makes a complete new folder beside it, checks that, then exchanges the two."""

    def __init__(self, top):
        self.top = os.path.realpath(os.path.expanduser(top))
        self.parent, name = os.path.split(self.top)
        self.new = os.path.join(self.parent, f".{name}.new")
        self.lock_file = os.path.join(self.parent, f".{name}.lock")
        self._lock = None

    def lock(self):
        with private():
            os.makedirs(self.parent, exist_ok=True)
        self._lock = os.open(self.lock_file, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
        try:
            fcntl.flock(self._lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise sv.Refused("the setup is open in another window") from None

    def close(self):
        if self._lock is not None:
            os.close(self._lock)
            self._lock = None

    def files(self):
        return sv.read_values(self.top) if os.path.lexists(self.top) else {}

    def save(self, changes):
        """Write {relative path: text, or None to remove}. Raises Refused or OSError with the folder unchanged, or
        Unconfirmed with the new folder in place."""
        with private():
            self._save(changes)

    def _save(self, changes):
        shutil.rmtree(self.new, ignore_errors=True)
        try:
            if os.path.isdir(self.top):
                shutil.copytree(self.top, self.new, symlinks=True)
            else:
                os.mkdir(self.new)
            for rel, text in changes.items():
                path = os.path.join(self.new, rel)
                if text is None:
                    with contextlib.suppress(FileNotFoundError):
                        os.unlink(path)
                    continue
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "w", encoding="utf-8") as f:
                    f.write(text)
            for dp, dns, fns in os.walk(self.new, topdown=False):
                for n in fns:
                    path = os.path.join(dp, n)
                    if not os.path.islink(path):
                        os.chmod(path, 0o600)
                        fsync(path)
                os.chmod(dp, 0o700)
                fsync(dp)
            sv.built(self.new)  # what `station_values.py check` runs
            if os.path.isdir(self.top):
                exchange(self.new, self.top)
            else:
                os.rename(self.new, self.top)
            try:
                fsync(self.parent)
            except OSError as e:
                raise Unconfirmed(e.strerror or type(e).__name__) from None
        finally:
            shutil.rmtree(self.new, ignore_errors=True)


def read_file(path):
    """The text of a file that the person names. Only a plain file is opened: a serial port has a name too."""
    path = os.path.expanduser(path)
    if not os.path.isfile(path):
        raise sv.Refused("there is no plain file with that name")
    if os.path.getsize(path) > sv.MAX_BYTES:
        raise sv.Refused("the file is too large")
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except (OSError, UnicodeDecodeError):
        raise sv.Refused("the file cannot be read as text") from None


def set_line(text, key, value):
    """A key = value file with the key set (None: removed). Each other line stays."""
    keep = [ln for ln in text.splitlines() if ln.split("#", 1)[0].partition("=")[0].strip().lower() != key]
    return "".join(f"{ln}\n" for ln in keep + ([f"{key} = {value}"] if value is not None else []))


def run_installer(argv, **pipes):
    """Run the installer and wait until it has ended by itself: (its status, its captured output). Ctrl-C reaches the
    installer from the terminal, and it then runs its transmit lock check and reports. subprocess.run would kill it
    0.25 s later. Each further Ctrl-C is only noted too. Raises Interrupted after a Ctrl-C."""
    caught = []
    # A handler, not SIG_IGN: the child gets the default action for a caught signal and can set its own.
    old = signal.signal(signal.SIGINT, lambda n, _frame: caught.append(n))
    try:
        with subprocess.Popen(argv, **pipes) as child:
            out = child.communicate()[0]
    finally:
        signal.signal(signal.SIGINT, old)
    if caught:
        raise Interrupted
    return child.returncode, out


def run_install(argv):
    """The one call of the installer for station files. The tests replace it."""
    return run_installer([*argv, "--review-values"])[0]


def systemctl(*args, root=False):
    """The one call of systemctl: (exit code, its output). The tests replace it. sudo asks at the terminal."""
    p = subprocess.run([*(["sudo"] if root else []), "systemctl", *args], stdout=subprocess.PIPE, text=True)
    return p.returncode, p.stdout


def installed_key_conf():
    return sv.read_text(os.path.join(sv.ETC, "gale-key.conf")) or ""


def plug_in_rules():
    """The port rules that start gale-key when the cable is connected, thus also at a restart of the computer."""
    out = []
    for path in sorted(p for d in UDEV_RULES for p in glob.glob(os.path.join(d, "*.rules"))):
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                text = f.read().replace("\\\n", " ")
        except OSError:  # netplan's rules are for root only; the rules of this installation can always be read
            continue
        lines = [ln for ln in text.splitlines() if not ln.lstrip().startswith("#")]
        if any("SYSTEMD_WANTS" in ln and "gale-key" in ln for ln in lines):
            out.append(os.path.basename(path))
    return out


def public_folder(top):
    """True for a folder in this program's folder or in any git checkout: both can be published. top is resolved."""
    repo = os.path.realpath(REPO)
    while True:
        if top == repo or os.path.lexists(os.path.join(top, ".git")):
            return True
        if top == os.path.dirname(top):
            return False
        top = os.path.dirname(top)


def radio_tool():
    """radio_install.py with all its files: that of this checkout, else that of the installed tree, else None."""
    return next((os.path.join(d, "tools", "radio_install.py") for d in (REPO, TREE)
                 if all(os.path.isfile(os.path.join(d, "tools", m)) for m in ("radio_install.py", *ri.RX_MODULES))), None)


def radio_check(argv):
    """(exit code, result) of the radio installer, for a dry run only."""
    p = subprocess.run([sys.executable, "-I", radio_tool(), "--dry-run", "--no-keying-start", "--json", *argv],
                       capture_output=True, text=True, errors="replace", stdin=subprocess.DEVNULL, timeout=120)
    try:
        return p.returncode, json.loads(p.stdout)
    except ValueError:
        return p.returncode or 1, {}


def may_open(port):
    return os.access(port, os.R_OK | os.W_OK)


def grant_port(port):
    """Gives this user the port until it is unplugged, as the installer does. It opens nothing. sudo asks at the terminal."""
    return subprocess.run(["sudo", "setfacl", "-m", f"u:{pwd.getpwuid(os.getuid()).pw_name}:rw", port]).returncode == 0


# ---- the subjects --------------------------------------------------------------------------------------------

class Setup:
    def __init__(self, folder, screen, install=run_install, system=None, check=radio_check, tool=radio_tool,
                 systemctl=systemctl, ask=sv.controller_status, installed=sv.installed_table,
                 key_conf=installed_key_conf, core=sv.api, state=STATE):
        self.folder, self.screen, self.install = folder, screen, install
        self.systemctl, self.ask, self.installed = systemctl, ask, installed
        self.key_conf, self.core, self.state = key_conf, core, state
        self.system, self.check, self.tool = system or ri.System(), check, tool
        self.files = folder.files()
        sv.check(self.files)

    def save(self, changes):
        self.folder.save(changes)
        self.files = self.folder.files()
        self.screen.say("Saved.")

    def value(self, prompt, make, do):
        """Ask until the value passes the installer's checks, then save it. Enter: no change."""
        while True:
            answer = self.screen.ask(prompt)
            if not answer:
                return False
            try:
                self.save(make(answer))
                return True
            except sv.Refused as e:
                self.screen.refused(e, do)

    def pick(self, what, find, missing, show=os.path.basename, hint=""):
        """One of the devices that find() gives. The person confirms one and selects from more. missing() says why
        there is none and what to do."""
        while True:
            found = find()
            if len(found) == 1:
                self.screen.say("", f"Found one {what}:", f"  {show(found[0])}")
                if self.screen.confirm("Use it?"):
                    return found[0]
                n = 0
            elif found:
                n = self.screen.choose(f"Found {len(found)} for the {what}. Select the one of the radio.{hint}",
                                       [show(f) for f in found] + ["None of these"])
                if n < len(found):
                    return found[n]
            else:
                self.screen.refused(*missing())
            if self.screen.choose(f"The {what} is not selected.", ["Look again", "Go back. Change nothing"]):
                raise Leave

    # -- the station call

    def running_call(self):
        """The call of the station on this computer, or None: it does not answer, or it has no call yet."""
        try:
            r = self.core({"cmd": "setup_status"})
        except (OSError, ValueError, sv.Refused):
            return None
        return None if r.get("setup_needed") else str(r.get("call") or "").upper() or None

    def call(self):
        now, runs = sv.station_of(self.files), self.running_call()
        if runs:
            self.screen.say("", "STATION CALL")
            if now and now != runs:
                self.screen.say(*sv.call_is_kept(runs, now)[:2])
            else:
                self.screen.say(f"The station on this computer has the call {runs}. It keeps this call.",
                                "This setup does not change it.")
            if not now or now != runs and self.screen.confirm(f"Write {runs} in your files?"):
                self.save({"appliance.conf": set_line(self.files.get("appliance.conf", ""), "station", runs)})
            return
        self.screen.say("", "STATION CALL", "This is the name of your station on the screen and in its records.",
                        "Examine it carefully: after the installation you cannot change it in this setup.",
                        f"Now: {now or '(empty)'}")
        def make(a):
            if "#" in a:  # in appliance.conf the text after a '#' is a comment: a part of the call is lost
                raise sv.Refused("a station call has no '#'")
            if not sv.own_call_ok(a.upper()):
                raise sv.Refused(f"a station call is {sv.OWN_CALL_WORDS}")
            return {"appliance.conf": set_line(self.files.get("appliance.conf", ""), "station", a.upper())}
        self.value("Type the station call. Enter: no change.", make,
                   "type 3 to 12 letters, digits or '-', with a letter, for example TEST-A.")

    # -- the services

    def tables(self):
        return sv.check_services(self.files)

    def chosen(self):
        """The services whose file is in the folder: the person confirmed their encryption."""
        return sorted(r[9:-5] for r in self.files if sv.kind_of(r) == "service")

    def title(self, name):
        return self.tables().get(name, {}).get("display_name") or name

    def add_service(self):
        tables, chosen = self.tables(), self.chosen()
        spare = [n for n in sorted(tables) if n not in chosen]
        n = 0 if not spare else self.screen.choose(
                               "SERVICE\nA service is one group of stations with its own addresses and rules.\n"
                               "Select a service that you use.",
                               [tables[s].get("display_name") or s for s in spare]
                               + ["Another service: I have its service file"], keep="no change")
        if n is None:
            return
        if n < len(spare):
            name = spare[n]
            with open(os.path.join(REPO, "plans", "services", f"{name}.json"), encoding="utf-8") as f:
                text = f.read()
        else:
            got = self.service_file()
            if got is None:
                return
            name, text = got
        self.encryption(name, text)
        self.address(name)
        if name in self.arq():  # nothing else uses the number
            self.node(name)
        if own_list(name):
            self.screen.say("", f"CHANNELS of {self.title(name)}", "The station uses the channel list of the program. Make "
                            "sure that you are permitted to", "use each channel. To use your own list, select the channels "
                            "in the list of values.")
        else:
            self.channels(name)

    def service_file(self):
        while True:
            path = self.screen.ask("Type the full name of the service file, for example /media/stick/name.json.\n"
                                   "Enter: go back.")
            if not path:
                return None
            try:
                text = read_file(path)
                try:
                    name = json.loads(text)["service"]
                except (ValueError, KeyError, TypeError):
                    raise sv.Refused("the file is not a service file") from None
                sv.service_name(str(name), "the service file")
                sv.check({**self.files, f"services/{name}.json": text})
                return name, text
            except sv.Refused as e:
                self.screen.refused(e, "get a correct service file from the person who manages the service.")

    def encryption(self, name, text=None):
        """Encryption and the module name, in the service file only. Without a Y nothing is written."""
        rel, fresh = f"services/{name}.json", text is not None
        text = text if fresh else self.files[rel]
        table = json.loads(text)
        messages, title = table["messages"], table.get("display_name") or name
        module = messages.get("module")
        if "module" not in messages:
            names = list(MODULES)
            module = names[self.screen.choose(f"MESSAGE RULES of {title}\nThe service file does not name its message "
                                              "rules. Ask the person\nwho manages the service. Select the rules.",
                                              [MODULES[m] for m in names])]
        self.screen.say("", f"ENCRYPTION of {title}", f"Message rules: {MODULES.get(module, module)}")
        self.module_note(module)
        self.screen.say("Off: each person who receives your signal can read the text.",
                        "On: the text is encrypted before it is transmitted. The other station must have the",
                        "same key.")
        if module == "ars":
            self.screen.say("The ARS key is published. It is not secret. With this key each person can read",
                            "the text, also when encryption is on.")
        self.screen.say("You are the operator. You are responsible for this choice: make sure that you are",
                        "permitted to use it on your channels. You cannot change it during operation.")
        if not fresh:
            self.screen.say(f"Now: {'ON' if messages['encryption'] else 'OFF'}")
        while True:
            n = self.screen.choose("Select the encryption.", ["Off", "On"], keep="" if fresh else "no change")
            on = messages["encryption"] if n is None else n == 1
            if self.screen.confirm(f"Encryption {'ON' if on else 'OFF'} for {title}. I am responsible for this "
                                   "choice."):
                break
            if not fresh:
                self.screen.say("No change.")
                return
            self.screen.say("The setup needs your confirmation. Select again, or type stop.")
        if (messages["encryption"], messages.get("module", "")) != (on, module):
            messages.update(encryption=on, module=module)
            text = json.dumps(table, indent=2, ensure_ascii=False) + "\n"
        self.save({rel: text})

    def module_note(self, module):
        if module not in MODULES:
            self.screen.say(f"The module {module} is not in this program, and this version of the setup cannot",
                            "install it. Until it is installed, the station composes no message for this service.")

    def address(self, name):
        rel = f"identity/{name}/own_address.txt"
        if self.tables()[name]["keying"]["identity_file"] is None:
            return
        now = " ".join(sv.lines(self.files.get(rel, "")))
        form, example = sv.address_form(self.tables()[name]["keying"]["call_pattern"])
        self.screen.say("", f"YOUR ADDRESS in {self.title(name)}",
                        "Other stations call you by this address. Without it, the station only listens.",
                        "If you have more than one, type a space between them.", f"Its form: {form}.",
                        f"Now: {now or '(empty)'}")
        self.value("Type your address. Enter: no change. Type - to remove it.",
                   lambda a: {rel: None if a == "-" else "".join(f"{w}\n" for w in a.upper().split())},
                   f"type an address of this form: {form}." + (f" For example {example}." if example else ""))

    def node(self, name):
        rel = f"identity/{name}/own_5066_address.txt"
        self.screen.say("", f"STANAG 5066 NODE ADDRESS in {self.title(name)}",
                        "STANAG 5066 is the method that stations use to send data and to confirm that it arrived. In it,",
                        "each station has its own number: the node address.",
                        "The person who manages the network gives it. If you do not have it, press Enter.",
                        f"Now: {' '.join(sv.lines(self.files.get(rel, ''))) or '(empty)'}")
        self.value("Type the node address. Enter: no change. Type - to remove it.",
                   lambda a: {rel: None if a == "-" else f"{a}\n"},
                   NODE_FORM + "0x0000101.")

    def arq(self):
        """The services that run ARQ, by the rule of the installer."""
        shipped = sv.with_shipped_tables({r: t.encode() for r, t in self.files.items()},
                                         os.path.join(REPO, "plans", "services"))
        return sv.arq_services(shipped)

    def peer_rows(self, name):
        return sv.peer_lines(self.files.get(f"peer/{name}/{sv.S5066_PEERS}", "").encode())

    def peers(self, name):
        """The node addresses of the other stations: peer/<service>/peer_5066_addresses.txt, 'CALL 0xADDRESS' lines."""
        rel = f"peer/{name}/{sv.S5066_PEERS}"
        while True:
            rows = self.peer_rows(name)
            self.screen.say("", f"NODE ADDRESSES OF THE OTHER STATIONS in {self.title(name)}",
                            "Your station uses them to confirm messages with a station. Without the node address of",
                            "a station, it cannot do this. The person who manages the network gives them.",
                            *(f"  {call}  {node}" for call, node in rows))
            n = self.screen.choose("Node addresses:", ["Add or change a station"] + ["Remove a station"] * bool(rows),
                                   keep="no change")
            if n is None:
                return
            if n == 1:
                k = self.screen.choose("Select the station to remove.", [call for call, _ in rows], keep="no change")
                if k is not None:
                    self.save({rel: self.peer_text(rel, rows[k][0])})
                continue
            call = self.screen.ask("Type the address of the other station in the service, for example TESTB.\n"
                                   "Enter: go back.").upper()
            if call:
                self.peer_node(name, call)

    def can_have_node(self, name, call):
        """False, with the reason, for an address that cannot have a node address."""
        try:
            sv.check({**self.files, f"peer/{name}/{sv.S5066_PEERS}": f"{call} 0x0000001\n"})
            return True
        except sv.Refused:
            self.screen.refused(f"{call} cannot have a node address. The address of a station has 1 to 15 letters or "
                                "digits, with no '-' and no space.", "correct the address, for example TESTB.")
            return False

    def peer_node(self, name, call):
        """The node address of one other station. Its address is examined first, before the person types a number."""
        rel = f"peer/{name}/{sv.S5066_PEERS}"
        if not self.can_have_node(name, call):
            return
        self.value(f"Type the node address of {call}: its number in STANAG 5066. The person who manages the network\n"
                   "gives it. Without it, your station cannot confirm messages with this station. Enter: no change.",
                   lambda a: {rel: self.peer_text(rel, call, a)}, NODE_FORM + "0x0000102.")

    def peer_text(self, rel, call, node=None):
        """The file with the line of call set (node None: removed; no line left: None). Each other line stays."""
        keep = [ln for ln in self.files.get(rel, "").splitlines() if ln.split("#", 1)[0].split()[:1] != [call]]
        if node is not None:
            line = f"{call} {node}"
            if not sv.peer_lines(line.encode()):  # the controller's own reader of this file
                raise sv.Refused("the controller does not take this node address")
            keep.append(line)
        text = "".join(f"{ln}\n" for ln in keep)
        return text if sv.peer_lines(text.encode()) else None

    def channels(self, name):
        rel = f"channels/{name}.json"
        shipped = os.path.isfile(os.path.join(REPO, "plans", rel))
        now = "your file" if rel in self.files else "the list of the program" if shipped else "(empty)"
        self.screen.say("", f"CHANNELS of {self.title(name)}", "The station uses only the channels in this list.",
                        "Make sure that you are permitted to use each channel.", f"Now: {now}")
        self.value("Type the full name of a channel file. Enter: no change. Type - to remove your file.",
                   lambda a: {rel: None if a == "-" else read_file(a)},
                   "examine the file, or get a correct one from the person who manages the service.")

    # -- the address book

    def book_line(self, row):
        return f"{row['name']}  {row.get('call') or ''}  {self.title(row['service'])}"

    def doubles_note(self):
        """Say which names are there two times. True: there is one."""
        names = double_names(book_rows(self.files))
        if names:
            self.screen.say("", f"The address book has a name two times: {', '.join(names)}.",
                            'To correct it, select "Address book", then "Remove a station".',
                            "Your values are not installed until then.")
        return bool(names)

    def book_file(self, path):
        text = read_file(path)
        rows = sv.rows(text, "book.csv", sv.BOOK_COLUMNS, ("name", "service"))
        names = double_names(rows)
        if names:
            raise sv.Refused(f"the file has a name two times: {', '.join(names)}. Give each station a different name")
        had = {name_key(r["name"]): r.get("call") or r["name"] for r in book_rows(self.files)}
        bad = [c for c in (sv.no_message_call(r, had.get(name_key(r["name"]))) for r in rows) if c]
        if bad:
            raise sv.Refused(f"messages cannot go to: {', '.join(bad)}. Use {sv.MESSAGE_CALL}. For ALE calls only, "
                             "give the ALE address in the column 'ale'")
        return {"book.csv": text}

    def book(self):
        while True:
            text = self.files.get("book.csv", "")
            rows = book_rows(self.files)
            self.screen.say("", "ADDRESS BOOK", "These are the stations that you send messages to.",
                            *(f"  {self.book_line(r)}" for r in rows))
            n = self.screen.choose("Address book:", ["Add a station", "Remove a station", "Use an address book file"],
                                   keep="no change")
            if n is None:
                return
            if n == 2:
                self.value("Type the full name of the file. Enter: go back.", self.book_file,
                           "correct the file. The installation guide, section 8, shows its form.")
                continue
            if n == 1:
                if rows:
                    k = self.screen.choose("Select the station to remove.", [self.book_line(r) for r in rows],
                                           keep="no change")
                    if k is not None:
                        self.save_book(text, rows[:k] + rows[k + 1:])
                continue
            self.add_station()

    def first_book(self):
        """The first run: the stations one after the other, with no list of tasks between them."""
        self.screen.say("", "ADDRESS BOOK", "These are the stations that you send messages to. To use a file of stations,",
                        "press Enter and select the address book in the list of values.")
        while self.add_station():
            pass

    def add_station(self):
        """One other station: its row in the book and its node address. False: the person typed no name."""
        name = self.screen.ask("Type the name of a station that you send messages to. Enter: no more stations.")
        if not name:
            return False
        text = self.files.get("book.csv", "")
        rows = book_rows(self.files)
        same = [i for i, r in enumerate(rows) if name_key(r["name"]) == name_key(name)]
        if len(same) > 1:
            self.doubles_note()
            return True
        if same:  # one name is one station: a second row would stop the installation
            self.screen.say("", "The address book has this name already:", f"  {self.book_line(rows[same[0]])}")
            if not self.screen.confirm("Replace it with new values?"):
                self.screen.say("Nothing was changed.")
                return True
        services = self.chosen() or sorted(self.tables())
        rule = f"Type its address in the service: {sv.MESSAGE_CALL}."
        arq = [self.title(s) for s in services if s in self.arq()]
        if arq and not sv.ADDRESS.fullmatch("A-B"):  # can_have_node refuses what the node address file does not take
            rule += f" In {' and '.join(arq)}, use no '-'."
        call = self.screen.ask(f"{rule} For example TESTB.").upper()
        before = rows[same[0]] if same else {}
        if re.fullmatch(r"[A-Z0-9-]{2,12}", call) and sv.no_message_call(
                {"call": call, "ale": before.get("ale")}, before.get("call")):
            self.screen.say(f"Nothing was saved. Messages go only to an address of {sv.MESSAGE_CALL}.",
                            "For ALE calls only, add the station on the BOOK screen, with its ALE address.")
            return True
        n = 0 if len(services) == 1 else self.screen.choose("Select the service.", [self.title(s) for s in services])
        svc = services[n]
        # An address that the book itself refuses is left to save_book, which says what the book takes.
        if re.fullmatch(r"[A-Z0-9-]{2,12}", call) and svc in self.arq() and not self.can_have_node(svc, call):
            self.screen.say("Nothing was saved. Add the station again.")
            return True
        new = {"name": name, "kind": "station", "call": call, "service": svc}
        old = None
        if same:  # its place, its name and its other columns stay; a station has no members
            old = rows[same[0]]
            rows[same[0]] = {**old, **new, "name": old["name"], **({"members": ""} if "members" in old else {})}
        else:
            rows.append(new)
        if self.save_book(text, rows):
            if old:
                self.drop_node(old, rows)
            if call and svc in self.arq() and call not in [c for c, _ in self.peer_rows(svc)]:
                self.peer_node(svc, call)
        return True

    def drop_node(self, old, rows):
        """After a contact was replaced: the node address line of its old address goes, unless a row still has it."""
        call, svc = str(old.get("call") or "").upper(), old.get("service")
        if call not in [c for c, _ in self.peer_rows(svc)]:
            return
        if any(str(r.get("call") or "").upper() == call and r.get("service") == svc for r in rows):
            return
        rel = f"peer/{svc}/{sv.S5066_PEERS}"
        self.save({rel: self.peer_text(rel, call)})

    def save_book(self, text, rows):
        head = next(csv.reader(io.StringIO(text)), [])
        head += [c for c in ("name", "kind", "call", "service") if c not in head]
        out = io.StringIO()
        w = csv.DictWriter(out, head, restval="", lineterminator="\n")
        w.writeheader()
        w.writerows(rows)
        try:
            self.save({"book.csv": out.getvalue()})
            return True
        except sv.Refused as e:
            self.screen.refused(e, "add the station again. The name has letters, digits, spaces, '-', '/' or '.', "
                                   "at most 64. The address has 3 to 12 letters, digits or '-', with one letter or more.")

    # -- the radio

    def table(self):
        try:
            rows = json.loads(self.files.get("radios.json", "{}")).get("radios") or []
        except (ValueError, AttributeError):
            rows = []
        return rows, next((r for r in rows if r.get("transmit")), None)

    def radio_state(self):
        if "radios.json" not in self.files:
            return "(empty)"
        row = self.table()[1]
        if row is None:
            return "no transmitter"
        return next((m["model"] for m in ri.load_models() if m["file"] == row.get("driver_file")), "from your files")

    def radio(self):
        if sv.head_row(self.files.get("radios.json", "{}")):
            self.screen.say("", "Your files name a transmitter on a Raspberry Pi. This setup does not change it.")
            return
        models = ri.load_models()
        while True:
            n = self.screen.choose(f"RADIO\nNow: {self.radio_state()}\nSelect your radio.",
                                   [m["model"] for m in models] + ["No transmitter"], keep="no change",
                                   lines=radio_list(models))
            if n is None:
                return
            if n == len(models):
                return self.no_transmitter()
            if models[n]["transmit"]:
                break
            self.screen.refused(f"this version cannot transmit with the {models[n]['model']}.",
                                "select another radio, or select \"No transmitter\".")
        if not models[n]["tested"]:
            self.screen.say("", f"Nobody has tested the {models[n]['model']} on a real radio: do the first transmission "
                            "into a dummy load.")
        try:
            self.transmitter(models[n])
        except Leave:  # back to the radio question: on a first run the radio must not be passed over
            self.screen.say("The radio values are not changed.")
            return self.radio()

    def no_transmitter(self):
        # The receiver's row stays when it names its input. {} is the installer's form for "no radio table".
        keep = [r for r in self.table()[0] if r.get("driver") == "ale-scan" and r.get("sdrInput")]
        self.save({"radios.json": json.dumps({"radios": keep} if keep else {}) + "\n", "gale-key.conf": None,
                   "core-settings.conf": None})
        self.screen.say("The files name no transmitter. If a radio is installed now, this does not remove it.")

    def transmitter(self, model):
        if self.tool() is None:
            self.screen.refused("the programs that examine a radio are not installed on this computer.",
                                "select \"No transmitter\" now and install. Then start this setup again and select "
                                "your radio.")
            return self.radio()
        self.screen.say("", "The control port is the USB connection that reads and sets the frequency of the radio.",
                        "The PTT port is the USB connection that tells the radio to transmit (PTT: push to talk).")
        ports = self.system.by_id_ports
        hint = ("\nTo find which adapter is which: remove one adapter, then select \"None of these\" and \"Look "
                "again\".")
        cat = self.pick("control port", lambda: ri.cat_candidates(ports()), self.no_control_port, self.adapter, hint)
        self.usable(cat)
        try:
            ptt = ri.choose_ports(self.system, cat, None, True)[1]
            self.screen.say("The PTT port is on the same device:", f"  {self.adapter(ptt)}")
        except ri.NotFound:
            ptt = self.pick("PTT port", lambda: [p for p in ports() if not ri.ptt_refusal(self.system, cat, p)],
                            lambda: self.no_ptt_port(cat), self.adapter, hint)
            self.usable(ptt)
        except ri.Refused as e:
            self.screen.refused(e, "use an interface with two ports, or two adapters of different types.")
            raise Leave from None
        apart = not ri.same_device(self.system, cat, ptt)
        if apart:
            self.screen.say("The control port and the PTT port are on two different USB adapters. Make sure that each one "
                            "is connected to the correct plug of the radio.")
        card = self.pick("sound card", self.system.audio_cards,
                         lambda: ("no USB sound card with input and output was found.",
                                  "connect the USB sound card of the radio interface. If it is connected already, this "
                                  "computer does not see it: examine it. Then look again."))
        line = ("rts", "dtr")[self.screen.choose(
            "PTT LINE\nThis line tells the radio to transmit. An incorrect line can keep the radio in transmit.\n"
            "Read it in the manual of your interface. The setup cannot find it for you.", ["RTS", "DTR"])]
        changes = self.radio_files(model, cat, ptt, card, line)
        argv = ["--radio", model["radio"], "--ptt-line", line, "--cat-port", cat, "--ptt-port", ptt,
                "--audio-card", card]
        if not self.dry_run(argv + ["--no-radio-check"], changes):
            raise Leave
        self.screen.say("", "The radio values are correct in form. The setup can now ask the radio for its frequency.")
        while True:
            if self.port_in_use(cat):
                if apart and self.installed_pair(cat, ptt):
                    self.screen.say("The station uses these two ports already. The setup does not read the radio again.")
                    break
                self.screen.say("The station controller uses the control port now. The setup cannot ask the",
                                "radio. This is not a fault of the radio or of the cable.")
                if apart:
                    self.screen.say("The station does not use this PTT port now, so the setup must read the radio first. "
                                    "To let it, the person who supports your station stops the station controller. "
                                    "Then select \"Try again\".")
            elif self.safe() != LOAD:
                if not apart:
                    break
                self.screen.say("Switch the radio on and connect it to a dummy load. Then select \"Try again\". If you "
                                "cannot do this now, select \"Go back\", then \"No transmitter\".")
            elif not self.reach_port(cat):
                pass
            elif self.dry_run(argv, changes):
                break
            elif apart:
                self.screen.say("Possibly the two adapters are in the wrong order: the control port is then the PTT "
                                "adapter. To correct this, select \"Go back\" and select the radio again.")
            if apart:  # no save of values that were not examined: see READ_FIRST in radio_install.py
                if self.screen.choose("NOTHING IS SAVED. With two separate adapters, the setup must read the radio one "
                                      "time, to know which adapter is which. The radio must be on, and connected to a "
                                      "dummy load.", ["Try again", "Go back. Change nothing"]):
                    raise Leave
                continue
            n = self.screen.choose("The radio was not read.", ["Try again", "Save the values without this check",
                                                               "Go back. Change nothing"])
            if n == 1:
                break
            if n == 2:
                raise Leave
        try:
            self.save(changes)
        except sv.Refused as e:
            self.screen.refused(e, "select the radio again. If the message stays, examine your radio files.")

    def adapter(self, port):
        """The port's name, and on a second line what tells its adapter from another one."""
        props = self.system.udev_props(port)
        socket = ri.usb_socket(props).rpartition("usb")[2]
        facts = [props.get("ID_MODEL", "").replace("_", " "),
                 f"serial number {props['ID_SERIAL_SHORT']}" if props.get("ID_SERIAL_SHORT") else "no serial number",
                 socket and f"USB socket {socket.rpartition(':')[2]}"]
        name = os.path.basename(port)
        return f"{name}\n     adapter: {', '.join(f for f in facts if f)}" if props else name

    def usable(self, port):
        """Leave, with the reason, for an adapter that the station cannot use."""
        if self.system.usb_twin(port):
            self.screen.refused(ri.SAME_IDENTITY + ".", "remove one of the two, or use another type of adapter. Then "
                                                        "select the radio again.")
            raise Leave

    def no_control_port(self):
        if self.system.by_id_ports():
            return ("this computer sees a USB serial port, but none that can be a control port.",
                    "use an interface with a control port. If it is connected already, do not connect it again.")
        return ("no USB serial port was found.",
                "connect the USB cable of the radio or its interface to this computer. If it is connected already, "
                "examine the cable and the power. Then look again.")

    def no_ptt_port(self, cat):
        """What to say when there is no port that can be the PTT port beside cat."""
        others = [ri.ptt_refusal(self.system, cat, p) for p in self.system.by_id_ports() if p != cat]
        if others:
            why = ri.SAME_IDENTITY + "." if ri.SAME_IDENTITY in others else "no other port can be the PTT port."
        else:
            why = ("this computer sees one USB serial port only. One port for both control and PTT is not supported "
                   "in this version.")
        return (why, "use a radio interface with two ports, or a second USB adapter for the PTT line. If the second "
                     "adapter is connected already, this computer does not see it: examine it. Then look again. Or go "
                     "back and select \"No transmitter\".")

    def port_in_use(self, cat):
        """True when the running controller has this control port: it holds the port for itself (radio_drivers.py)."""
        row = next((r for r in self.installed_rows() if r.get("transmit")), None)
        if row is None or self.unit(CONTROLLER)["ActiveState"] != "active":
            return False
        port = row.get("cat_port")
        return port is None or os.path.realpath(port) == os.path.realpath(cat)

    def installed_pair(self, cat, ptt):
        """True when the installed radio has exactly these two ports."""
        row = next((r for r in self.installed_rows() if r.get("transmit")), {})
        return all(row.get(key) and os.path.realpath(row[key]) == os.path.realpath(port)
                   for key, port in (("cat_port", cat), ("ptt_port", ptt)))

    def installed_rows(self):
        try:
            return json.loads(self.installed() or "{}").get("radios") or []
        except (ValueError, AttributeError):
            return []

    def radio_files(self, model, cat, ptt, card, line):
        rows, row = self.table()
        if row is not None and row.get("driver_file") == model["file"]:
            table = json.loads(self.files["radios.json"])  # the person's own table: only the devices change
            row = next(r for r in table["radios"] if r.get("transmit"))
            row.update(cat_port=cat, ptt_port=ptt)
            for p in table.get("patchConnectionsTable") or []:
                if p.get("patchPortA") == f"{row['radio']}:data":
                    p["patchPortB"] = f"audio:{card}"
        else:
            old = next((r for r in rows if r.get("driver") == "ale-scan"), None)
            table = ri.build_table(model, model["radio"], cat, ptt, True, bool(old) or self.system.sdrplay_device(),
                                   (old or {}).get("sdrInput"), card)
        conf = self.files.get("gale-key.conf", "")
        for key, v in (("cat-port", None), ("ptt-port", None), ("ptt-line", line), ("audio-card", card)):
            conf = set_line(conf, key, v)  # the ports are in the radio table
        return {"radios.json": ri.jdump(table).decode(), "gale-key.conf": conf,
                "core-settings.conf": f"ptt-line = {line.upper()}\n"}

    def dry_run(self, argv, changes):
        """The radio installer's own check of these values. It changes nothing."""
        with tempfile.TemporaryDirectory(prefix=".radio-check.", dir=self.folder.parent) as d:
            os.mkdir(os.path.join(d, "radios"))
            for rel, text in {**self.files, **changes}.items():
                if rel == "radios.json" or rel.startswith("radios/"):
                    with open(os.path.join(d, rel), "w", encoding="utf-8") as f:
                        f.write(text)
            code, result = self.check([*argv, "--table", os.path.join(d, "radios.json")])
        if code == ri.EXIT_OK:
            return True
        do = {ri.EXIT_NOTFOUND: "examine the cable, the power of the radio, and the CAT speed in the radio menu.",
              ri.EXIT_REFUSED: "correct what the message names. If it names a missing package, install with "
                               "\"No transmitter\" first."}.get(code, "start the setup again. If the message stays, "
                                                               "report it.")
        self.screen.refused(result.get("error", "the radio check failed"), do)
        return False

    def reach_port(self, cat):
        """True when this user can open the control port, or there is no such file to judge. On a new computer the user
        is not in the group dialout, and a new group needs a new login: permit this port now."""
        port = os.path.realpath(self.system.p(cat))
        if not os.path.exists(port) or may_open(port):
            return True
        self.screen.say("", "This user account cannot open the control port yet. The computer can ask for your password "
                        "to permit it.")
        if grant_port(port) and may_open(port):
            return True
        self.screen.refused("this user account has no permission to open the control port. The radio and the cable are "
                            "not the cause.", "select \"Try again\" and type the password of this account. If the message "
                            "stays, ask the person who supports your station to permit this user to open serial ports "
                            "(group dialout).")
        return False

    def safe(self):
        """LOAD, OFF, or None. Asked before each step that can open a port of the radio."""
        n = self.screen.choose("IS THE RADIO SAFE?\nThe radio can transmit for a moment when a program opens its port.",
                               ["The radio is on, and connected to a dummy load", "The radio is off, or not connected",
                                "No, or I am not sure"])
        if n == 2:
            self.screen.say("The setup does not open a port of the radio.")
        return (LOAD, OFF, None)[n]

    # -- the start of the transmit programs, now and at each start of the computer

    def ready(self):
        """Start the units of KEYING and enable them, so that they start with the computer (Alex, 2026-12-29), or leave
        them as they were. It writes no marker and does no transmit step: gale-key and its approver keep each of their
        own checks."""
        s = self.screen
        at_start = ("At each start of the computer the radio can transmit for a moment, also when no person is there.",
                    "A radio on a dummy load, or a radio that is off, is safe.")
        s.say("", "MAKE THE STATION READY TO TRANSMIT",
              "This choice starts the programs that transmit, now and at each start of the computer.", *at_start)
        if self.safe() != LOAD:
            s.say("Nothing was started. Connect the radio to a dummy load. Then select this again.")
            return
        refusal = self.cannot_start()
        if refusal:
            s.refused(*refusal)
            return
        units = [u for u in KEYING if self.unit(u)["LoadState"] == "loaded"]
        if APPA not in units:
            s.say("The transmitter for STANAG 5066 data is not installed. The station does not send this data.")
        off = [u for u in units if self.unit(u)["ActiveState"] != "active"]
        new = [u for u in units if not self.enabled(u)]
        if off or new:
            if off:
                s.say("", "The setup will start these programs, in this order:", *(f"  {u}: {KEYING[u]}" for u in off),
                      "The radio can transmit for a moment when gale-key starts.")
            if new:
                s.say("", "These programs will also start at each start of the computer:",
                      *(f"  {u}: {KEYING[u]}" for u in new), *at_start)
            if off:
                s.say("First the setup makes sure that radio silence (EMCON) is on. The station then sends nothing, also",
                      "no message that waits, until you turn radio silence off on the station screen. The automatic",
                      "permissions go off. The settings do not change.")
            s.say("This choice does no transmit step. The computer can ask for your password.")
            if not s.confirm("Do this now?"):
                s.say("Nothing was changed.")
                return
            if off and not self.silent(turn_on=True):
                s.refused("radio silence (EMCON) could not be turned on. Nothing was started.",
                          "turn radio silence on with F11 on the station screen. Then select this again.")
                return
        else:
            s.say("The programs run already, and they start at each start of the computer.")
        done, why, enabling = False, None, False
        with signals_noted() as caught:  # a second Ctrl+C must not end the rollback
            try:
                code = self.systemctl("start", *off, root=True)[0] if off else 0
                why, status = (f"the start failed (exit {code})", {}) if code else self.fault(units, bool(off))
                if not why and not caught and new:
                    enabling = True
                    code = self.systemctl("enable", *new, root=True)[0]
                    if code or not all(self.enabled(u) for u in new):
                        why = f"the programs could not be set to start with the computer (exit {code})"
                if not why and not caught:
                    sv.record_units(self.state, dict.fromkeys(new, "enabled"))
                    self.started(units, status)
                done = not why and not caught
            finally:
                if not done:
                    for n in STOP_SIGNALS:  # ignored, so that the stop command inherits it
                        signal.signal(n, signal.SIG_IGN)
                    # After an interruption a start can still be in progress, so each one is stopped.
                    self.undo(off, [u for u in off if caught or not why or self.runs(u)], new if enabling else [])
        if caught:
            raise KeyboardInterrupt
        if why:
            s.refused(f"{why}.", "examine the USB cable and the power of the radio. If you installed the radio after "
                                 "the last restart of the computer, restart the computer. Then select this again.")

    def stop_at_start(self):
        """Stop the units of KEYING and disable them: the station does not transmit, also after a restart."""
        s = self.screen
        s.say("", "STOP THE TRANSMIT PROGRAMS, ALSO AT EACH START",
              "The programs that transmit stop now, and they do not start with the computer. The station cannot transmit",
              'until you select "Make the station ready to transmit" again.')
        units = [u for u in KEYING if self.unit(u)["LoadState"] == "loaded"]
        if not units:
            s.say("The programs that transmit are not installed. Nothing was changed.")
            return
        if not s.confirm("Stop them?"):
            s.say("Nothing was changed.")
            return
        code = self.systemctl("disable", "--now", *units, root=True)[0]
        enabled = [u for u in units if self.enabled(u)]
        sv.record_units(self.state, {u: "disabled" for u in units if u not in enabled})
        left = [u for u in units if self.runs(u)]
        if left:
            s.say("", "SWITCH THE RADIO OFF. These programs did not stop:", *(f"  {u}" for u in left),
                  "Restart the computer.")
        if enabled:
            s.say("", "These programs still start with the computer:", *(f"  {u}" for u in enabled))
        if code or left or enabled:
            s.refused(f"the programs could not all be stopped (exit {code}).", "select this again.")
            return
        s.say("The programs that transmit are off. They stay off after a restart of the computer.")
        rules = plug_in_rules()
        if rules:
            s.say("These files still start gale-key when the USB cable is connected, also at a restart:",
                  *(f"  {r}" for r in rules))

    def started(self, units, status):
        """What is true after the start: what holds the station, what is missing, and what a restart does."""
        s, core = self.screen, self.core_status() or {}
        s.say("", "The programs that transmit are on.")
        silent = core.get("emcon") is not False
        missing = [w for w in status.get("why_not") or [] if w != "EMCON is on"]
        if silent:
            s.say("RADIO SILENCE (EMCON) IS ON. The station sends nothing until you turn it off.")
        elif status.get("ready") is True:
            s.say("THE STATION CAN TRANSMIT NOW.")
        if missing:
            s.say("These steps are missing:", *(f"  {w}" for w in missing),
                  "On the station screen open SETTINGS, then STEPS. It has DUMMY LOAD and FIRST ON AIR.",
                  f'The bench key and the PTT line step are in mARScom Station Setup: select "{TEST_TX}".',
                  "First do DUMMY LOAD and turn radio silence off. FIRST ON AIR is possible only after them.")
        if silent:
            n = sum(core.get(k) or 0 for k in ("queued", "written"))  # as the question of F11 counts them
            s.say(*([f"Messages that wait: {n}."] if n else []),
                  "Examine the OUTBOX screen of the station. A message that waits can go out when you turn radio",
                  "silence off. Cancel each message that you do not want to send.",
                  "To transmit, or to do a transmit step: press F11 on the station screen. It tells how many messages wait",
                  "and which automatic modes are on. Press y to turn radio silence off, or n to keep it on.")
        rules = plug_in_rules()
        s.say("These programs now start at each start of the computer. Each start turns radio silence (EMCON) on: the",
              "station sends nothing until you turn it off. At each start the radio can transmit for a moment, also when",
              "no person is there. A radio on a dummy load, or a radio that is off, is safe.",
              'To stop this: select "Stop the transmit programs, also at each start" in this setup.',
              *(["These files also start gale-key when the USB cable is connected:", *(f"  {r}" for r in rules)]
                if rules else []))

    def core_status(self):
        """The status of the station from the message core, or None. In practice another station answers."""
        try:
            r = self.core({"cmd": "status"})
        except (OSError, ValueError, sv.Refused):
            return None
        return None if r.get("training") else r

    def silent(self, turn_on=False):
        """True when the message core says that radio silence (EMCON) is on. Each start of the core turns it on, and
        gale-key reads it before each key. Nothing here turns it off."""
        if turn_on:
            try:
                self.core({"cmd": "emcon", "on": "Y"})
            except (OSError, ValueError, sv.Refused):
                return False
        return (self.core_status() or {}).get("emcon") is True

    def unit(self, name):
        keys = ("LoadState", "ActiveState", "UnitFileState", "MainPID")
        out = self.systemctl("show", *(f"--property={k}" for k in keys), name)[1]
        return {**dict.fromkeys(keys, ""), **dict(ln.split("=", 1) for ln in out.splitlines() if "=" in ln)}

    def enabled(self, name):
        return self.unit(name)["UnitFileState"].startswith("enabled")

    def runs(self, name):
        try:
            return self.unit(name)["ActiveState"] not in ("inactive", "failed")
        except (OSError, subprocess.SubprocessError):
            return True

    def cannot_start(self):
        """Why the units must not be started and what to do, or None. Reads only."""
        if sv.head_row(self.installed()):
            return ("the transmitter of this station is on a Raspberry Pi.",
                    "do the steps for the Raspberry Pi in the transmit guide.")
        if os.path.exists(ENG_MARKER):
            return "a test uses the radio now.", "wait for the end of the test. Then select this again."
        if any(self.unit(u)["LoadState"] != "loaded" for u in KEYING if u != APPA):
            return ("the programs that transmit are not installed.",
                    "select your radio and install. Restart the computer. Then select this again.")
        if self.unit(CONTROLLER)["ActiveState"] != "active":
            return ("the station controller does not run.",
                    "restart the computer. If the message stays, install again.")
        core = self.core_status()
        if core is None or not isinstance(core.get("emcon"), bool):
            return ("the message core does not answer, or the practice (TRAINING) is on. The setup cannot turn radio "
                    "silence on.", "end the practice on the TRAINING screen. If it is off, restart the computer.")
        return None

    def fault(self, units, held):
        """(why the units do not run correctly or None, gale-key's own status). A unit that starts and ends again gets
        a new process: the process must be the same one after SETTLE_S. held: radio silence must be on, for the core
        and for gale-key. With no readable keying file gale-key reports no EMCON, and keys nothing."""
        first = {u: self.unit(u)["MainPID"] for u in units}
        status = None
        for _ in range(ANSWER_TRIES):
            try:
                status = self.ask(sv.KEY_SOCKET)
                break
            except (OSError, ValueError):
                time.sleep(1)
        if not isinstance(status, dict) or status.get("ok") is not True or status.get("service") != "gale-key":
            return "gale-key does not answer", {}
        if status.get("ptt_port") != "held":
            return "gale-key cannot open the PTT port of the radio", status
        if status.get("controller_cgroup") != "resolved":
            return "gale-key does not find the station controller", status
        time.sleep(SETTLE_S)
        for u in units:
            now = self.unit(u)
            if now["ActiveState"] != "active" or now["MainPID"] != first[u]:
                return f"{u} does not stay on", status
        if held and not (status.get("emcon", True) is True and self.silent()):
            return "radio silence (EMCON) does not stay on", status
        return None, status

    def undo(self, started, stop, enabled=()):
        """Stop what this choice started, and disable what it enabled. A program that ran before stays, and one that was
        enabled before stays enabled. The last look is always taken, and shown
        when there is a screen. A program whose state cannot be read counts as one that runs."""
        if enabled:
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                self.systemctl("disable", *enabled, root=True)
        still = []
        for u in enabled:
            try:
                if self.enabled(u):
                    still.append(u)
            except (OSError, subprocess.SubprocessError):
                still.append(u)
        with contextlib.suppress(OSError):  # the record can say already that they start with the computer
            sv.record_units(self.state, {u: "disabled" for u in enabled if u not in still})
        left = []
        for _ in range(STOP_TRIES):
            if stop:
                with contextlib.suppress(OSError, subprocess.SubprocessError):
                    self.systemctl("stop", *stop, root=True)
            left = stop = [u for u in started if self.runs(u)]
            if not left:
                break
        with contextlib.suppress(OSError):  # the terminal can be gone
            if still:
                self.screen.say("", "These programs still start with the computer:", *(f"  {u}" for u in still),
                                'Select "Stop the transmit programs, also at each start".')
            if left:
                self.screen.say("", "SWITCH THE RADIO OFF. These programs did not stop:", *(f"  {u}" for u in left),
                                "Restart the computer.")
            elif started:
                self.screen.say("", "The programs that this choice started are off again.")
            if started:
                self.screen.say("Radio silence (EMCON) stays on. To turn it off, press F11 on the station screen and answer the question.")

    # -- the run

    def items(self):
        call, runs = sv.station_of(self.files), self.running_call()
        out = [("Station call", (call or "(empty)") + (f" (not in use: the station keeps {runs})"
                                                       if call and runs and call != runs else ""), self.call)]
        arq = self.arq()
        for s in self.chosen():
            def read(rel):
                return " ".join(sv.lines(self.files.get(rel, ""))) or "(empty)"
            t, table = self.title(s), self.tables()[s]
            out += [(f"{t}: encryption", "ON" if table["messages"]["encryption"] else "OFF",
                     lambda s=s: self.encryption(s)),
                    (f"{t}: your address", read(f"identity/{s}/own_address.txt"), lambda s=s: self.address(s))]
            if s in arq:
                n = len(self.peer_rows(s))
                out += [(f"{t}: node address", read(f"identity/{s}/own_5066_address.txt"), lambda s=s: self.node(s)),
                        (f"{t}: node addresses of the other stations", count(n) if n else "(empty)",
                         lambda s=s: self.peers(s))]
            out += [(f"{t}: channels", "your file" if f"channels/{s}.json" in self.files else
                     "the list of the program" if own_list(s) else "(empty)",
                     lambda s=s: self.channels(s))]
        n = len(list(csv.DictReader(io.StringIO(self.files.get("book.csv", "")))))
        return out + [("Add a service", "", self.add_service), ("Radio", self.radio_state(), self.radio),
                      ("Address book", count(n), self.book),
                      ("Make the station ready to transmit", "", self.ready),
                      ("Stop the transmit programs, also at each start", "", self.stop_at_start)]

    def transmit_note(self):
        return "It does not transmit."

    def run(self):
        s = self.screen
        s.say("STATION SETUP", f"This setup writes your station files. {self.transmit_note()}",
              "Type stop at any question to stop. The saved values stay.", f"Folder: {self.folder.top}")
        now, runs = sv.station_of(self.files), self.running_call()
        if not now or runs and runs != now:
            self.call()
        if not self.chosen():
            self.add_service()
        if "radios.json" not in self.files:
            self.radio()
        if "book.csv" not in self.files:
            self.first_book()
        self.doubles_note()
        while True:
            items = self.items()
            n = s.choose("YOUR VALUES. Select a value to change it, or a task.",
                         [f"{label}: {state}" if state else label for label, state, _ in items], keep="finish")
            if n is None:
                if self.doubles_note() or self.unfinished():
                    continue
                break
            items[n][2]()
        return self.finish()

    def unfinished(self):
        """True after it says what must be chosen before finishing: the list is shown again."""
        return False

    def finish(self):
        s = self.screen
        if not self.files:
            s.say("There are no values. Nothing was written.")
            return 0
        for note in sv.built(self.folder.top)[2]:
            s.say(f"Note: {plain(note)}")
        for name in self.chosen():
            self.module_note(self.tables()[name]["messages"].get("module"))
        empty = [label for label, state, _ in self.items() if state == "(empty)"]
        if empty:
            s.say("", "These values are empty:", *(f"  {label}" for label in empty))
        argv = ["bash", INSTALL, "--station-files", self.folder.top]
        if not self.installed_already():
            s.say("", "Your values pass the checks. They are saved, and not installed yet.")
        else:
            s.say("", "Your values pass the checks. They are the same as at the last installation.",
                  "You do not need to install them again, unless a check or a message tells you to.")
            if not s.confirm("Install them again?"):
                return 0
        if self.no_radio_to_open():
            later = s.choose("INSTALL NOW?", ["Install", "Do not install now"]) == 1
        elif self.install_reads_the_radio():
            later = s.choose("INSTALL NOW? IS THE RADIO SAFE?\nThe control port and the PTT port are on two different "
                             "adapters. The installation must read the radio, so the radio must be on.",
                             ["Install. The radio is on, and connected to a dummy load", "Do not install now"]) == 1
        else:
            later = s.choose("INSTALL NOW? IS THE RADIO SAFE?\nThe radio can transmit for a moment when a program opens "
                             "its port.", ["Install. The radio is on, and connected to a dummy load",
                                           "Install. The radio is off, or not connected", "Do not install now"]) == 2
        if later:
            s.say("Not installed. When you install, " + ("switch the radio on and connect a dummy load."
                  if self.install_reads_the_radio() else "connect a dummy load or switch the radio off."),
                  "Then start this setup again.")
            return 0
        code = self.install(argv)
        self.files = self.folder.files()  # the review can have taken a value of the station
        if code:
            s.refused(f"the installation stopped (exit {code}).",
                      "read the lines above and correct what they name. Then start this setup again.")
            return 1
        fault, runs, call = self.radio_not_installed(), self.running_call(), sv.station_of(self.files)
        kept = [k for k in sv.read_kept(os.path.join(self.state, sv.KEPT)) if k != "station call"]
        if runs and call and runs != call:  # the installer has shown the whole text already
            s.say("", "NOT COMPLETE: YOUR FILES DO NOT AGREE WITH THE STATION",
                  f"The station keeps its call, {runs}. The call {call} in your files is not in use.")
        if kept:
            s.refused(f"these values were changed on the station, and it keeps them: {', '.join(kept)}. Those of your files "
                      "are not in use.", "change them on the station screen, or correct your files.")
        if not fault and (kept or runs and call and runs != call):
            s.say("The other values are installed. This setup gave no permission to transmit.")
            return 1
        if fault:
            s.say("", "The other values are installed. This setup gave no permission to transmit.")
            s.refused(*fault)
            return 1
        s.say("The installation is complete. This setup gave no permission to transmit.")
        if self.table()[1] is not None and not sv.head_row(self.files["radios.json"]):
            if self.enabled(KEYER):
                s.say("The programs that transmit start at each start of the computer. Restart the computer to use the new "
                      "files. A radio on a dummy load, or a radio that is off, is safe.")
            else:
                s.say("", "To transmit, do these steps in this order:",
                      "  1. Connect the radio to a dummy load. Restart the computer.",
                      f"  2. {self.again()}.",
                      '  3. Select "Make the station ready to transmit".',
                      "  4. Do what that choice then tells you: the STEPS screen and F11.")
        return 0

    def installed_already(self):
        """True when the station has these values from an installation: only Station Setup keeps that record."""
        return False

    def no_radio_to_open(self):
        """True only when the files say "No transmitter" and this computer has no installed radio or keying program."""
        files = self.files.get("radios.json")
        return (files is not None and not sv.head_row(files) and self.table()[1] is None
                and not sv.head_row(self.installed())
                and not any(r.get("transmit") for r in self.installed_rows())
                and self.unit(KEYER)["LoadState"] != "loaded")

    def install_reads_the_radio(self):
        """True when the installation has a radio of two adapters to install: radio_install.py then must read it."""
        row = self.table()[1] or {}
        cat, ptt = row.get("cat_port"), row.get("ptt_port")
        return bool(cat and ptt and not any(r.get("transmit") for r in self.installed_rows())
                    and not ri.same_device(self.system, cat, ptt))

    def again(self):
        """How the person opens this setup again."""
        return "Start this setup again"

    def station_line(self):
        """The PTT line that the station keys on, or None: it does not answer, or has none."""
        try:
            return (self.core({"cmd": "keying_settings"}).get("keying") or {}).get("ptt_line")
        except (OSError, ValueError, sv.Refused):
            return None

    def radio_not_installed(self):
        """What is not true of the installed radio after an installation, and what to do, or None. install.sh installs
        a radio one time only, and ends without an error when the USB devices are not there."""
        if sv.head_row(self.files.get("radios.json", "{}")) or sv.head_row(self.installed()):
            return None
        if sv.open_card_change(self.state) is not None:
            return sv.CARD_OPEN
        mine, change = self.table()[1], "This version of the installation cannot change or remove an installed radio."
        ask = "ask the person who supports your station. Until then, do not transmit with this station."
        if mine is None:
            if any(r.get("transmit") for r in self.installed_rows()):
                return f"a radio stays installed, but your files name no transmitter. {change}", ask
            return None
        if any(self.unit(u)["LoadState"] != "loaded" for u in KEYING if u != APPA):
            return ("the radio is not installed. Usually, the computer did not find its USB devices.",
                    "make sure that the computer sees the USB cables and the sound card of the radio. Then start this "
                    "setup again and install again.")
        try:
            conf = sv.key_values(self.key_conf(), "the installed gale-key.conf")
            table = json.loads(self.installed())
        except (OSError, ValueError, sv.Refused):
            return "the setup cannot read the installed radio values.", ask
        want = sv.key_values(self.files.get("gale-key.conf", ""), "gale-key.conf")
        want.setdefault("ptt-line", sv.key_values(self.files.get("core-settings.conf", ""),
                                                  "core-settings.conf").get("ptt-line", ""))
        # The line that keys is the setting of the station; the installed file keeps the first one only. With the line
        # in core-settings.conf, the review and the list of kept values say where the station's line is different.
        line = conf.get("ptt-line", "").lower() != want["ptt-line"].lower()
        if line and sv.key_values(self.files.get("core-settings.conf", ""), "core-settings.conf").get("ptt-line"):
            line = not self.station_line()
        if (table != json.loads(self.files["radios.json"]) or line
                or want.get("audio-card", conf.get("audio-card")) != conf.get("audio-card")):
            return (f"your radio values are not installed. The station uses the earlier radio values. {change}",
                    f"to keep the installed radio, select it again in this setup. To use the new radio, {ask}")
        return None


def main(argv=None, screen=None, setup_class=Setup, **parts):
    p = argparse.ArgumentParser(description="Guided setup of the station files (docs/guided-setup.md).")
    p.add_argument("--dir", default=DEFAULT_DIR, help=f"the station files folder (default {DEFAULT_DIR})")
    args = p.parse_args(argv)
    screen = screen or Screen()
    folder = Folder(args.dir)
    if os.geteuid() == 0:
        screen.refused("this is the root account.", "start the setup again as the station user.")
        return 2
    if os.path.realpath(REPO) == os.path.realpath(TREE):
        screen.refused("this is the installed copy of the setup. It cannot run the installation.",
                       "start scripts/guided_setup.py in the folder that you installed from.")
        return 2
    if public_folder(folder.top):
        screen.refused("the folder is in the program's own folder or in a git checkout, which can be public.",
                       "use a folder in your home folder.")
        return 2
    try:
        folder.lock()
        return setup_class(folder, screen, **parts).run()
    except Interrupted:
        return 130
    except (Stop, KeyboardInterrupt):
        screen.say("", "Stopped. The saved values are complete. Start the setup again to continue.")
        return 3
    except sv.Refused as e:
        screen.refused(e, "close the other window. Then start again." if "another window" in str(e)
                       else "correct what the message names. Then start the setup again.")
        return 2
    except Unconfirmed as e:
        screen.refused(f"the new values are saved, but the disk did not confirm them: {e}.",
                       "examine the disk. Then start the setup again and make sure that the values are correct.")
        return 1
    except (OSError, subprocess.SubprocessError) as e:
        why = getattr(e, "strerror", None) or type(e).__name__
        screen.refused(f"a step failed: {why}. The earlier files are not changed.",
                       "examine the free space and the rights of the folder. Then start again.")
        return 1
    finally:
        folder.close()


if __name__ == "__main__":
    sys.exit(main())
