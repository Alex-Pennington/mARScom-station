#!/usr/bin/python3 -IB
# SPDX-License-Identifier: GPL-3.0-or-later
"""Local station installer, operator editor and read-only startup check."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

SCRIPT = Path(__file__).resolve()
sys.path.insert(0, str(SCRIPT.parent))
import guided_setup as gs  # noqa: E402  (it puts tools/ on the path)
import alsa_inventory  # noqa: E402
import station_review as review  # noqa: E402

sv, ri = gs.sv, gs.ri
APP = "marscom-setup"
CHECK = "marscom-check.service"
VALUES = Path(gs.DEFAULT_DIR).expanduser()
STATE = Path(gs.STATE)
CONFIRMATION = STATE / "confirmed-setup.sha256"
LAST_CHECK = STATE / "startup-check.txt"
AGAIN = 'Open "mARScom Station Setup" again (or run ~/.local/bin/marscom-setup --edit)'
KIOSK = Path("/etc/systemd/system/gale-kiosk.service")


def devices(system):
    """Read the inventory and udev names only. Do not probe a serial port."""
    ports = system.by_id_ports()
    pairs = [(a, b) for a in ri.cat_candidates(ports) for b in ports
             if not ri.ptt_refusal(system, a, b) and not system.usb_twin(a) and not system.usb_twin(b)]
    cards = system.audio_cards()
    if not pairs:
        raise sv.Refused("no suitable control and PTT port pair. Connect the radio interface or choose no transmitter.")
    if not cards:
        raise sv.Refused("no USB sound card with input and output. Connect it or choose no transmitter.")
    return pairs, cards


def check_radio(files, system):
    if "radios.json" not in files or sv.no_table(files):
        return
    if sv.head_row(files["radios.json"]):
        return  # the radio is on a Raspberry Pi: nothing of it is on this computer
    for row in json.loads(files["radios.json"]).get("radios", []):
        if row.get("transmit"):
            pairs, cards = devices(system)
            if (row.get("cat_port"), row.get("ptt_port")) not in pairs:
                raise sv.Refused("the selected USB ports are missing. Reconnect the interface and retry.")
            key = sv.key_values(files.get("gale-key.conf", ""), "gale-key.conf")
            if key.get("audio-card") not in cards:
                raise sv.Refused("the selected USB sound card is missing. Reconnect it or choose the card again.")


def checked(args):
    return subprocess.run(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60).returncode == 0


def missing_radio(system):
    """True when the installed USB radio is not connected now. Reads names only."""
    table = sv.installed_table()
    row = next((r for r in review.radio_rows(table) if r.get("transmit")), None)
    if row is None or sv.head_row(table):
        return False
    ports = {os.path.basename(p) for p in system.by_id_ports()}
    if any(row.get(k) and os.path.basename(row[k]) not in ports and not os.path.exists(row[k])
           for k in ("cat_port", "ptt_port")):
        return True
    conf = sv.read_text(os.path.join(sv.ETC, "gale-key.conf")) or ""
    card = sv.key_values(conf, "gale-key.conf").get("audio-card")
    return bool(card) and card not in system.audio_cards()


def problems(files, state, api, run=checked, folder=VALUES, boot=False, notes=None, system=None):
    """Return operator actions. The startup service prints no station values. Only the check at startup expects
    radio silence: each start turns it on, and in operation the operator turns it off."""
    errors, notes = [], [] if notes is None else notes
    absent = missing_radio(system or ri.System())
    if absent:
        errors.append("The radio is not connected. Connect its USB cables and sound card, and switch it on. Wait one "
                      "minute. Then check again: ~/.local/bin/marscom-setup --check. If the check still fails, restart "
                      "the computer.")
    if not run(["systemctl", "--user", "is-active", "--quiet", "appliance-core.service"]):
        errors.append("Message service stopped. Reopen the installer and retry the service step.")
    if not absent and not run(["systemctl", "is-active", "--quiet", gs.CONTROLLER]):
        errors.append("Controller stopped. Check the radio interface. Then restart the computer and check again.")
    if not run(["bash", gs.INSTALL, "--verify"]):
        # --verify leaves this file when the version of the release folder is the cause.
        errors.append(" ".join(sv.CARD_OPEN) if sv.open_card_change(state) is not None else
                      (sv.read_text(os.path.join(state, "version.cause")) or "").strip() or
                      "Installed files or services differ. Run the installer again and check the station call.")
    if len(errors) > absent:
        return errors
    twice = gs.double_names(gs.book_rows(files))
    if twice:
        # The startup service prints no station values, so it names no contact.
        errors.append(("The address book of your setup has a name two times" + ("" if boot else f": {', '.join(twice)}"))
                      + ". Open Station Setup, select Address book, and remove one of the two.")
        files = {rel: text for rel, text in files.items() if rel != "book.csv"}
    plan = review.Review(files, state, api)
    if plan.new or not sv.station_of(files):
        return ["Station setup is incomplete. Open Station Setup and apply the station call."]
    if plan.silent:
        notes.append("Radio silence (EMCON) is on.")
    elif boot:
        errors.append("Radio silence is off. Restore EMCON on the station screen (F11) before continuing.")
    else:
        table = sv.installed_table()
        if any(r.get("transmit") for r in review.radio_rows(table)):
            can = " The station can send."
        elif table or "radios.json" in files:
            can = " This station receives only: it has no transmitter."
        else:
            can = ""
        notes.append("Radio silence (EMCON) is off." + can)
    if plan.conflicts or plan.asks or plan.differences:
        names = ", ".join(dict.fromkeys(plan.differences)) or "station values"
        errors.append(f"Check {names} in Station Setup. Review the active values and apply the corrections.")
    for rel, text in files.items():
        kind = sv.kind_of(rel)
        if kind in ("channel", "service"):
            if kind == "service":
                text = sv.named_table(text.encode(), os.path.basename(rel)).decode()
            if sv.read_text(os.path.join(sv.ETC, rel)) != text:
                errors.append(f"The {kind} table differs. Review that service in Station Setup and apply it again.")
    if "core-channels.csv" in files:
        rows = sv.rows(files["core-channels.csv"], "core-channels.csv", sv.CHANNEL_COLUMNS, ("name", "service"))
        active = {c["name"].upper(): c for c in api({"cmd": "channels_list"})["channels"]
                  if c.get("held") is not False}
        for row in rows:
            channel = active.get(row["name"].upper(), {})
            if (channel.get("service") != row["service"] or
                    row.get("label") and row["label"].upper() != channel.get("label", "").upper()):
                errors.append("The active channel plan differs. Check Channels and apply the plan again.")
                break
    if "radios.json" in files and not absent:
        # Use the same installed table, audio card and PTT checks as the editor.
        editor = gs.Setup(gs.Folder(str(folder)), gs.Screen(), core=api)
        fault = editor.radio_not_installed()
        try:
            check_radio(files, editor.system)
        except sv.Refused:
            fault = True
        if fault:
            errors.append("The active radio differs. Leave it off and check the radio selection and USB connections.")
    return list(dict.fromkeys(errors))


def show_last_check():
    """The result of the check at the last start: that check has no screen."""
    text = sv.read_text(LAST_CHECK)
    if text:
        when, *lines = text.splitlines()
        print(gs.wrap("\n".join([f"Check at the last start ({when}):", *(f"  {line}" for line in lines),
                                  "Check now:"])))


def verify(boot=False):
    """Check on demand, and once at each login manager start. Never start a station service."""
    if not boot:
        show_last_check()
    for attempt in range(12 if boot else 1):
        if attempt:
            time.sleep(5)
        notes = []
        try:
            files = sv.built(str(VALUES))[0]
            errors = problems(files, str(STATE), sv.api, boot=boot, notes=notes)
            if sv.read_text(CONFIRMATION) != sv.State.h(files):
                errors.append("Unconfirmed station files. Reopen Station Setup, review the draft and apply it.")
        except (OSError, sv.Refused, ValueError, KeyError, TypeError, subprocess.SubprocessError):
            errors = ["Cannot read the station. Check its services and open Station Setup to retry."]
        if not errors:
            break
    if boot:
        sv.write_private(LAST_CHECK, "\n".join([time.strftime("%Y-%m-%d %H:%M"),
                                                *(errors or ["No fault found."])]) + "\n")
    if errors:
        print(gs.wrap("\n".join([*errors, *notes])))
        return 1
    print(gs.wrap("\n".join(["Station services are running. Checked values agree.", *notes])))
    return 0


def retry(argv, screen, run):
    """Always re-enter at stage 0. The installer checks completed stages and retries missing work."""
    while True:
        code = run(argv)
        if not code:
            return 0
        if code != 1 or not screen.confirm("The installation stopped. Keep the radio off. Correct the reported "
                                          "problem. Recheck completed stages and retry?"):
            return code


def monitor_check(drm=Path("/sys/class/drm")):
    connectors = list(drm.glob("card*-*/status"))
    if not any(port.read_text().strip() == "connected" for port in connectors):
        raise sv.Refused("no connected monitor found. Check the display cable or choose the local browser.")


def preflight(options, usb, screen, system):
    if os.geteuid() == 0:
        raise sv.Refused("sign in as the station user. Run setup without sudo.")
    if usb:
        pairs, cards = devices(system)
        screen.say(f"Found {len(pairs)} possible port pair(s) and {len(cards)} USB audio card(s).",
                   "Select the correct devices in the editor. No port has been opened.")
    # Reuse the installer's OS, space, monitor, ownership and lock checks before creating any files.
    code, out = gs.run_installer(["bash", gs.INSTALL, "--dry-run", *options],
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    if code:
        for line in out.splitlines():
            if "STOP:" in line or "REFUSED:" in line:
                screen.say(line)
        raise sv.Refused("correct the problem above and retry. Use a supported system with 3 GiB free in your home "
                         "folder. For Ubuntu choose the local browser.")
    if "monitor" in options:
        monitor_check()


def write_launcher(path, data):
    """Replace only our own launcher files, by rename."""
    path.parent.mkdir(parents=True, exist_ok=True)
    marker = "# mARScom station setup\n"
    if path.is_symlink() or path.exists() and not path.read_text().startswith(marker):
        raise sv.Refused(f"{path.name} belongs to another program. Move it aside and retry.")
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as f:
        f.write(marker + data)
    os.replace(f.name, path)


def command_link(binary, screen):
    """~/.local/bin/marscom-setup opens this release folder. Only our own command of a folder that is gone is replaced,
    after a question."""
    if not os.path.lexists(binary):
        binary.symlink_to(SCRIPT)
        return
    other = f"{binary} belongs to another program. Move it aside and retry."
    if not binary.is_symlink():
        raise sv.Refused(other)
    if binary.resolve() == SCRIPT:
        return
    old = Path(os.readlink(binary))
    if (old.parent.name, old.name) != (SCRIPT.parent.name, SCRIPT.name):
        raise sv.Refused(other)
    folder = old.parent.parent
    if binary.exists():
        raise sv.Refused(f"the command marscom-setup opens another release folder: {folder}. To use this folder, move "
                         "that folder away. Then run scripts/install.sh --guided here again.")
    if screen is None or not screen.confirm(f"The command marscom-setup uses a release folder that is not there now:\n"
                                            f"  {folder}\nUse this folder instead?"):
        raise sv.Refused("the command marscom-setup was not changed. Put the release folder back, or run "
                         "scripts/install.sh --guided again and answer Y.")
    binary.unlink()
    binary.symlink_to(SCRIPT)


# The menu entry's terminal closes when its program ends, so this script waits for Enter: after a good end, after each
# stop, and when the setup does not start. A terminal that the person opened runs the command without this script.
# The trap keeps the script alive at Ctrl+C; the setup still gets the signal.
MENU_WINDOW = """trap : INT QUIT
"$@"
status=$?
case $status in 126|127) echo "Station Setup did not start. Run scripts/install.sh --guided in the release folder." ;; esac
printf '\\nPress Enter to close this window.\\n'
read -r _
exit "$status"
"""


def shortcuts(home, screen=None):
    """Give the logged-in user one editor and a read-only boot check."""
    binary = home / ".local/bin" / APP
    binary.parent.mkdir(parents=True, exist_ok=True)
    command_link(binary, screen)
    window = home / ".local/bin" / (APP + "-window")
    write_launcher(window, MENU_WINDOW)
    write_launcher(home / ".local/share/applications" / (APP + ".desktop"),
                   "[Desktop Entry]\nType=Application\nName=mARScom Station Setup\nTerminal=true\n"
                   f'Exec=/bin/sh "{window}" "{binary}" --edit\nCategories=Settings;\n')
    write_launcher(home / ".config/systemd/user" / CHECK,
                   "[Unit]\nDescription=Check mARScom station after startup\nAfter=appliance-core.service\n"
                   "[Service]\nType=oneshot\nExecStart=%h/.local/bin/marscom-setup --boot-check\n"
                   "TimeoutStartSec=180\n[Install]\nWantedBy=default.target\n")
    for args in (["daemon-reload"], ["enable", CHECK]):
        if gs.systemctl("--user", *args)[0]:
            raise sv.Refused("cannot enable the startup check. Sign in locally and retry installation.")


def wait_silence(screen, api):
    """An apply changes a station only in radio silence. The person turns it on; nothing here does."""
    while True:
        try:
            if api({"cmd": "setup_status"}).get("setup_needed"):
                return
            status = api({"cmd": "status"})
        except (OSError, ValueError, sv.Refused):
            return  # the installer reports a station that does not answer
        if status.get("emcon") is not False or status.get("training"):
            return  # the review refuses the practice (TRAINING)
        screen.say("", "Radio silence (EMCON) is off. It must be on while your setup is installed.",
                   "Press F11 on the station screen to turn it on.")
        screen.ask("Then press Enter. Type stop to stop: your saved setup stays.")


class Editor(gs.Setup):
    """The guided setup, for the operator of a station that is installed."""

    def head(self):
        """The radio of this station is on a Raspberry Pi."""
        return bool(sv.head_row(self.files.get("radios.json", "{}")) or sv.head_row(self.installed()))

    def again(self):
        return AGAIN

    def installed_already(self):
        """True when these values are those of the last installation that ended well, and the radio of the files is
        installed. CONFIRMATION is written by operate()."""
        return (sv.read_text(CONFIRMATION) == sv.State.h(sv.built(self.folder.top)[0])
                and not self.radio_not_installed())

    def channels_text(self, rows):
        return ", ".join(f"{c['name']} ({review.title(self.files, c['service'])})"
                         for c in rows if c.get("held") is not False) or "(none)"

    def live_contacts(self):
        if not self.running_call():
            return None
        try:
            return review.live_book(self.core)
        except (OSError, ValueError, KeyError, sv.Refused):
            return None

    def transmit_note(self):
        if any(a == self.test_transmitter for _, _, a in self.items()):
            return f'It transmits only in "{gs.TEST_TX}", after your Y.'
        return super().transmit_note()

    def items(self):
        """The three transmit choices are there only with a transmitting USB radio on this computer."""
        installed = not self.head() and any(r.get("transmit") for r in self.installed_rows())
        out = []
        for label, value, action in super().items():
            if action == self.ready and not (installed and self.table()[1] is not None):
                continue
            if action == self.stop_at_start and not installed:
                continue
            if action == self.radio and self.head():
                value = "on a Raspberry Pi"
            live = self.live_contacts() if action == self.book else None
            if live is not None:
                mine = {gs.name_key(r["name"]) for r in gs.book_rows(self.files)}
                if mine != set(live):
                    value = f"{len(mine)} in your setup, {len(live)} on the station"
            out.append((label, value, action))
            if action == self.radio and installed and self.table()[1] is not None and \
                    os.path.exists(os.path.join(self.state, "radio-side.done")):
                now = self.card_of(self.files.get("gale-key.conf", "")) or "(empty)"
                out.append(("Radio sound card", now, self.sound_card))
            if action == self.ready:
                out.append((gs.TEST_TX, "", self.test_transmitter))
        return out

    # -- the sound card of an installed radio (Alex-Pennington/mARScom-station#17)

    @staticmethod
    def card_of(conf):
        return sv.key_values(conf, "gale-key.conf").get("audio-card")

    def sound_card(self):
        """Another sound card for the installed radio. Reads names only: no port and no sound device is opened, and
        nothing keys. The installation shows the change again and writes it after its Y."""
        s = self.screen
        now = self.card_of(self.files.get("gale-key.conf", ""))
        remedy = ("connect the USB sound card of the radio interface. It must have an input and an output. Then "
                  "select this again.")
        while True:
            proc = self.system.p("/proc")
            found = sorted({e["card"] for e in alsa_inventory.audio_inventory(proc)})
            usable = self.system.audio_cards()
            if not found:
                s.refused("this computer sees no sound card.", remedy)
                return
            n = s.choose(f"SOUND CARD OF THE RADIO\nNow: {now or '(empty)'}\nSelect the card of the radio.",
                         found, keep="no change",
                         lines=[f"  {i}  {c}" + ("" if c in usable else
                                                  "  (not a USB card with an input and an output)")
                                for i, c in enumerate(found, 1)])
            if n is None or found[n] == now:
                s.say("The sound card is not changed.")
                return
            new = found[n]
            if new in usable:
                break
            s.refused(f"the card {new} is not a USB card with an input and an output.", remedy)
        s.say("", f"Sound card: {now or '(empty)'} -> {new}")
        if not s.confirm("Save this change?"):
            s.say("Nothing was changed.")
            return
        changes = {"gale-key.conf": gs.set_line(self.files.get("gale-key.conf", ""), "audio-card", new)}
        table = json.loads(self.files["radios.json"])
        radio = self.table()[1].get("radio")
        for row in table.get("patchConnectionsTable") or []:
            if row.get("patchPortA") == f"{radio}:data":
                row["patchPortB"] = f"audio:{new}"
        changes["radios.json"] = ri.jdump(table).decode()
        try:
            self.save(changes)
        except sv.Refused as e:
            s.refused(e, "select the radio again.")
            return
        s.say('Select "finish" and install. The installation shows this change and asks for Y.')

    # -- the bench key and the PTT line step (Alex, 2026-12-30), by the path of tools/bench_steps.py

    def bench_tools(self):
        """(bench_steps, the station as it reaches it, its facts). Imported here: the editor needs no numpy."""
        import bench_steps
        return bench_steps, bench_steps.StationIO(), lambda: bench_steps.s0.station_facts(need_sdr=False)

    def not_ready_to_test(self, bench, io, service):
        """The one thing that prevents the test now and what to do, or None. Reads only: the station checks again."""
        again = "Then select this again."
        if os.path.exists(gs.ENG_MARKER):
            return "a test uses the radio now.", f"wait for the end of the test. {again}"
        if self.unit(gs.KEYER)["ActiveState"] != "active":
            return "the transmit programs are off.", f'select "Make the station ready to transmit". {again}'
        core = self.core_status()
        try:
            steps = bench.rows(io)
        except bench.s0.Refused:
            core = None
        if core is None:
            return ("the message core does not answer, or the practice (TRAINING) is on.",
                    f"end the practice on the TRAINING screen. If it is off, restart the computer. {again}")
        if (steps.get("dummy_load") or {}).get("ok") is not True:
            return "DUMMY LOAD is not confirmed.", f"on the station screen open SETTINGS, then STEPS. Do DUMMY LOAD. {again}"
        status = io.gale_key_status()
        if (((status or {}).get("services") or {}).get(service) or {}).get("listen_only"):
            # gale-key keys nothing for a service that has no address of this station (measured: ARS).
            name = self.title(service)
            how = (f'select "{name}: your address"' if service in self.chosen() else
                   f'select "Add a service", then {name}')
            return (f"the test transmits in {name}, and the station has no address of yours there.",
                    f"{how}. Give your ham radio call. Finish and install. {again}")
        if core.get("emcon") is not False:
            return ("radio silence (EMCON) is on.",
                    "cancel on the OUTBOX screen each message that you do not want to send. Then press F11 on the "
                    f"station screen and press y. {again}")
        if isinstance(status, dict) and status.get("keyed") is True:
            return "another transmission is in progress.", f"wait for its end. {again}"
        interlock = ((status or {}).get("interlock") or {}).get("dummy_load") or {}
        ok, detail = bench.walk.gale_key_healthy(status)
        if not ok or interlock.get("ok") is not True:
            return (f"the transmit program is not ready: {detail if not ok else 'its dummy load check does not hold'}.",
                    f"examine the USB cables and the power of the radio. Restart the computer. {again}")
        return None

    def test_transmitter(self):
        """One 5 s tone after the person's Y, then the PTT line step after the person saw the TX light. The key and
        both steps are bench_steps': the core's step_prepare and step_confirm, with every gate of the station."""
        s = self.screen
        s.say("", gs.TEST_TX.upper(),
              "The radio will transmit a 1000 Hz tone for 5 seconds into the dummy load.",
              "Look at the TX light of the radio: it must come on for the tone, then go off.",
              "To cut the tone, press Ctrl+C.")
        try:
            bench, io, facts_fn = self.bench_tools()
            facts = facts_fn()
        except ImportError:
            s.refused("a program that this test needs is not installed.", "run the installer again.")
            return
        except bench.s0.Refused as e:
            s.refused(f"this station cannot be tested: {e}.",
                      "run the installer again. If this stays, send the text above to the person who supports you.")
            return
        fault = self.not_ready_to_test(bench, io, facts["service"])
        if fault:
            s.refused(*fault)
            return
        if not s.confirm("Transmit the tone now?"):
            s.say("Nothing was transmitted.")
            return
        s.say("", "Look at the TX light now.")
        said = []  # bench_steps' own lines are for the engineering menu: the person does not see them
        off = "If the TX light is on, switch the radio off."
        try:
            try:
                bench.bench(io, facts, said.append)
            except bench.s0.Interrupted:
                # Again, whatever the station says now: bench() sends no unkey for a Ctrl+C that comes while it still
                # starts the key, and a second Ctrl+C can have ended its wait.
                with gs.signals_noted():
                    bench.s0.abort(io, said.append)
                s.say("", "Stopped. The station reports that it does not transmit.", off)
                raise KeyboardInterrupt from None
        except bench.s0.PttUnconfirmed:
            s.say("", "SWITCH THE RADIO OFF NOW.", "The station cannot confirm that the radio stopped transmitting.")
            return
        except bench.s0.Refused as e:
            if any(line.startswith("PASS key:") for line in said):
                s.refused(f"the tone was sent, but the station cannot be read: {e}.", "select this again.")
            else:
                s.say("", "Nothing was transmitted.")
                s.refused(*(self.not_ready_to_test(bench, io, facts["service"])
                            or (f"{e}.", "correct this. Then select this again.")))
            return
        except (bench.s0.Failed, bench.s0.Driver, OSError) as e:
            s.refused(f"the test failed: {e}.", f"{off} Then select this again.")
            return
        try:
            light = s.confirm("Did the TX light come on during the tone, and go off after it?")
        except BaseException:  # stop, Ctrl+C or the end of the input is not a yes
            s.say("", *self.clear_ptt_line(bench, io))
            raise
        if not light:
            self.no_tx_light(bench, io)
            return
        try:
            bench.ptt_line(io, said.append)
        except (bench.s0.Refused, bench.s0.Failed, bench.s0.Driver) as e:
            s.refused(f"the PTT line step was not made: {e}.", "select this again.")
            return
        try:
            on_air = (bench.rows(io).get("first_on_air") or {}).get("ok")
        except bench.s0.Refused:
            on_air = None
        s.say("", "THE TRANSMIT TEST IS DONE. The station has recorded it.")
        if on_air is True:
            s.say("FIRST ON AIR is done already. You do not need to do it again.")
            return
        if on_air is None:
            s.say("Next: on the station screen open SETTINGS, then STEPS. It shows the next step.")
            return
        s.say("Next: on the station screen open SETTINGS, then STEPS. Do FIRST ON AIR.",
              "It transmits. Read its question first. Use a dummy load, or the antenna on a free channel",
              "that you are permitted to use.",
              "This test counts for one hour. Do FIRST ON AIR in this time. After that, STEPS shows the bench key",
              "as the next step, and you must do this test again.")

    def clear_ptt_line(self, bench, io):
        """Takes back an earlier PTT line step, for both lines; the lines that tell the person the result."""
        try:
            with gs.signals_noted():  # a Ctrl+C must not stop the clear
                bench.ptt_line_clear(io, lambda _line: None)
        except Exception as e:  # noqa: BLE001 - each failure must reach the person
            why = str(e) or type(e).__name__
            return ["THE STATION COULD NOT CLEAR THE PTT LINE STEP.", "SWITCH THE RADIO OFF. DO NOT TRANSMIT.",
                    "An earlier PTT line step can still be recorded.",
                    f"Send this text to the person who supports you: {gs.plain(why)}"]
        return ["The station now has no PTT line step, for RTS or for DTR. It does not send a message until this "
                "test is good."]

    def no_tx_light(self, bench, io):
        cleared = self.clear_ptt_line(bench, io)
        try:
            steps = bench.rows(io)
        except bench.s0.Refused:
            steps = {}
        other = {"rts": "DTR", "dtr": "RTS"}.get(str(steps.get("ptt")).lower(), "the other one")
        self.screen.say(
            "", "THE PTT LINE STEP WAS NOT MADE.",
            "If the TX light is ON NOW: switch the radio off.",
            "If it did not come on, or did not go off:",
            f"  1. On the station screen open SETTINGS. Change PTT line to {other}.",
            "     The station uses it at once. The next install here shows the two PTT lines: choose 1 to keep",
            "     the line of the station.",
            "     If your interface has an RTS/DTR switch, set it to the same line.",
            "  2. Examine the plug of the PTT adapter.",
            "Then select this test again.",
            "", *cleared)

    def book(self):
        live = self.live_contacts()
        if live:
            mine = {gs.name_key(r["name"]) for r in gs.book_rows(self.files)}
            other = [n for n in live if n not in mine]
            if other:
                self.screen.say("", f"Also on the station: {', '.join(other)}.")
        return super().book()

    def radio(self):
        if self.head():
            self.screen.say("", "The radio is on a Raspberry Pi. This setup does not change it.")
            return
        return super().radio()

    def run(self):
        if self.head():
            self.screen.say("", "THE RADIO OF THIS STATION IS ON A RASPBERRY PI",
                            "Here you can change the services, addresses, node addresses, channels and contacts",
                            "of this computer.",
                            "You cannot change the radio or the Raspberry Pi, and you cannot start or stop the",
                            "transmit programs. For these, ask the person who supports your station.")
        if self.running_call():
            files = self.files
            if gs.double_names(gs.book_rows(files)):  # run() says it and the address book corrects it
                files = {rel: text for rel, text in files.items() if rel != "book.csv"}
            active = review.Review(files, self.state, self.core)
            channels = self.core({"cmd": "channels_list"})["channels"]
            radio = "on a Raspberry Pi" if self.head() else next(
                (r.get("radio") or "installed" for r in self.installed_rows() if r.get("transmit")), "no transmitter")
            self.screen.say("ACTIVE STATION", f"Station call  {active.status['call']}", f"Radio  {radio}",
                            f"Active channels  {self.channels_text(channels)}",
                            # call() says this one just below, with what to do.
                            *active.lines, *(c for c in active.conflicts if c != review.CALL_CONFLICT),
                            *(f"{q} The setup asks you about it before it installs."
                              for q, *_ in active.asks.values()))
            if active.silent is False:
                self.screen.say("", "Radio silence (EMCON) is off. You can change your setup now. Before it is "
                                "installed,", "press F11 on the station screen to turn radio silence on.")
        return super().run()

    def unfinished(self):
        try:
            if not sv.station_of(self.files) or not self.chosen() or "radios.json" not in self.files and not self.head():
                raise sv.Refused("select a station call, a service and a radio or No transmitter before finishing.")
            check_radio(self.files, self.system)
        except sv.Refused as e:
            self.screen.refused(e, "correct it with the list below, or type stop. The saved values stay.")
            return True
        return False

    def finish(self):
        self.screen.say("REVIEW YOUR SETTINGS", *(f"{k}  {v}" for k, v, _ in self.items() if v))
        files = sv.built(self.folder.top)[0]
        if "core-channels.csv" in files:
            rows = sv.rows(files["core-channels.csv"], "core-channels.csv", sv.CHANNEL_COLUMNS, ("name", "service"))
            self.screen.say(f"Channels to apply  {self.channels_text(rows)}")
        before, stopped = self.card_of(self.key_conf()), sv.open_card_change(self.state) is not None
        try:
            return super().finish()
        finally:  # also after Ctrl+C in a later stage of the installation
            after = self.card_of(self.key_conf())
            if sv.open_card_change(self.state) is not None:
                self.screen.say("", *sv.CARD_OPEN)
            elif before and (stopped or after != before):
                self.screen.say("", f"The sound card of the radio is now set to {after}.", *review.CARD_STEPS)


def operate(args, screen):
    monitor = KIOSK.exists() if args.screen is None else args.screen == "monitor"
    options = ["--screen", "monitor"] if monitor else ["--screen", "none", "--keep-desktop"]
    if not args.edit:
        screen.say("STATION INSTALLATION", "Use a supported x86-64 computer with Linux Mint 22.3 or Ubuntu 24.04.",
                   "Keep the radio off or connected to a dummy load. The installer masks ModemManager.",
                   "The station monitor replaces the desktop at startup." if monitor else
                   "The local browser uses the desktop. No radio is required.")
        if not args.dry_run and args.screen is None and not KIOSK.exists():
            if screen.choose("Select the display.", ["Local browser", "Station monitor on Linux Mint"]) == 1:
                options = ["--screen", "monitor"]
                screen.say("The station monitor replaces the desktop at startup.")
        usb = args.usb or (not args.dry_run and screen.choose("Select the equipment to check.",
                           ["No transmitter", "Local USB radio and audio interface"]) == 1)
        preflight(options, usb, screen, ri.System())
        screen.say("The computer passed the installation checks.")
        if args.dry_run:
            return 0
        if not screen.confirm("Install the station programs and the startup check on this computer?"):
            return 3
        code = retry(["bash", gs.INSTALL, *options], screen, lambda cmd: gs.run_installer(cmd)[0])
        if code:
            return code
        shortcuts(Path.home(), screen)
    else:
        verify()

    applied = False

    def apply(argv):
        nonlocal applied
        wait_silence(screen, sv.api)
        # An edit can require a new radio safety answer. Never repeat one without asking.
        expected = sv.State.h(sv.built(str(VALUES))[0])
        receipt = STATE / review.RECEIPT
        receipt.unlink(missing_ok=True)
        code = gs.run_install([*argv, *options])
        if code == 0:
            # Keep the reviewed fingerprint only. A draft saved later is not a confirmed setup. The review can have
            # taken a value of the station into the files: then its own fingerprint counts.
            sv.write_private(CONFIRMATION, sv.read_text(receipt) or expected)
            applied = True
        return code

    code = gs.main([], screen, setup_class=Editor, install=apply)
    if code == 0 and applied:
        return verify()
    return code


def main():
    p = argparse.ArgumentParser(description=__doc__)
    modes = p.add_mutually_exclusive_group()
    for action in ("edit", "check", "boot-check", "dry-run"):
        modes.add_argument("--" + action, action="store_true")
    p.add_argument("--screen", choices=("monitor", "none"))
    p.add_argument("--usb", action="store_true", help="check for a local USB radio interface and sound card")
    args = p.parse_args()
    if args.check or args.boot_check:
        return verify(args.boot_check)
    screen = gs.Screen()
    try:
        return operate(args, screen)
    except gs.Interrupted:
        return 130
    except (gs.Stop, EOFError, KeyboardInterrupt):
        print("Stopped. Run Station Setup again to continue.")
        return 3
    except sv.Refused as e:
        screen.refused(e, "correct this problem and run Station Setup again.")
        return 2
    except (OSError, subprocess.SubprocessError):
        screen.refused("a local step failed.", "check your permissions and free space. Run Station Setup again.")
        return 1


if __name__ == "__main__":
    sys.exit(main())
