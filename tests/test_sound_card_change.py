#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""mARScom-station#17: Station Setup changes the sound card of an installed radio, on the real message core.

  GALE_REHEARSE_CORE=/path/to/appliance-core python3 -I tests/test_sound_card_change.py

NOT RUN when it was committed (Munin was busy with the final tests). The first run is red/green by the helper.

What runs for real: station_setup.Editor (the row "Radio sound card"), guided_setup.Folder (the save of the values),
station_review.main (the review and its Y), station_radio.sound_card (the write of the installed files),
station_values (tables, check, run_loaders child), tools/radio_install.py (the files of an installed radio, as the
installer writes them), tools/radio_mode.py (the antenna hash that the DUMMY LOAD confirmation is tied to) and the
message core (appliance-core) that they ask through sv.api on a TCP port. The core runs in its own practice mode,
--loopback-pair (two stations in one process, a simulated link, nothing on the air), in a temporary folder on a free
port. It is started in radio silence (EMCON on) and the test never releases it. No dict answers for the core.

LIMITS for the auditor, by name:
 * SOUND CARDS ARE MADE UP. There is no sound device behind them. The scripts read only names: they list
   <root>/proc/asound/card*/{id,usbid,pcm*c,pcm*p} (tools/alsa_inventory.py, tools/audio_setup.py) through
   ri.System(root), the path the installer's own tools give for a test root. The test builds that tree in a temporary
   folder: CODEC and Device are USB cards that record and play, Mic is a USB card with a capture stream only (no
   playback). No kernel module, no virtual computer and nothing of this host's /proc/asound is used.
 * THE INSTALLED FILES ARE UNDER A TEST ROOT: <root>/etc/greybeard-ale/{radios.json,gale-key.conf} and
   <root>/etc/systemd/system/gale-rx.service, written by tools/radio_install.py (build_table, render_key_conf,
   render_rx_unit) and changed by station_radio.Host(root=...) ("a test root: direct writes, no sudo, no command run").
   So "systemctl daemon-reload" of sound_card() is planned and NOT run here.
 * SYSTEMD IS A STAND-IN: Editor asks `systemctl show` through its own argument `systemctl=`. The test answers that the
   units are loaded, inactive and disabled, and fails on any other systemctl call. This host is no installed station.
 * The station call and the values are applied to the core by sv.core(), as the installation does; the modem is the
   core's own simulated link, not the modem program, and no controller (gale-rx, gale-key) runs, so the core's
   receivers_status has no radio rows.
 * The bench step of DUMMY LOAD itself (the approver's step "dummy_load", tools/gale_key.py approve()) is NOT run. The
   test writes the confirmation file with the two functions that step uses (gale_key.antenna_now and
   gale_key.interlock_text with gale_key.ATTESTED, written by gale_key.write_whole) and asks the program's own check,
   gale_key.check_interlock (the one the bench key runs), whether it holds: yes before the Y, refused with
   radio_mode.ANTENNA_CHANGED after it, and yes again after a new confirmation. That check opens no device and keys
   nothing. Three host inputs are named: gale_key.HOST_CONF is the test root's gale-key.conf (the host "has gale-key
   installed"), gale_key.FAKES with GALE_KEY_TEST_MARKER_UID is gale-key's own test seam for the owner of a marker
   (on a station it is root; here it is this user), and the marker is in a folder of the test.

"No serial port opened, nothing keyed" is OBSERVED, not assumed. A Python audit hook records (and changes nothing) each
open() and each subprocess that this process makes while the operation runs; /proc/<core pid>/fd of the core is read;
the commands sent to the core are recorded by a wrapper of sv.api that passes each one on to the real core; and the
core's own status (emcon, receivers_status) is read before and after. NOT seen: what the child process of
sv.run_loaders opens (it is a python child that reads the radio table; only its start is recorded).

Where the script gives only text, the test matches the script's line and names it (station_setup.py sound_card(),
station_review.py Review.radio_line / CARD_STEPS). No word of a screen is changed by this test.

Without GALE_REHEARSE_CORE the test is skipped when a person runs it, and fails under the harness (HARNESS_UNIT_DIR):
a step that cannot run is a failure.
"""
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "tools")]
import gale_key  # noqa: E402
import radio_mode  # noqa: E402
import station_radio  # noqa: E402
import station_review as review  # noqa: E402
import station_setup as op  # noqa: E402

gs, sv, ri = op.gs, op.sv, op.ri

# ---- what the process does, recorded. The hook changes nothing; it is inert until a test turns it on.
RECORD = None
DEVICE_PREFIXES = ("/dev/tty", "/dev/serial", "/dev/snd", "/dev/ptmx", "/dev/pts")
BANNED_PROGRAMS = {"systemctl", "sudo", "udevadm", "aplay", "arecord", "speaker-test", "amixer", "stty"}


def _audit(event, args):
    if RECORD is None:
        return
    if event == "open" and isinstance(args[0], (str, bytes, os.PathLike)):
        RECORD.append(("open", os.fsdecode(args[0])))
    elif event in ("subprocess.Popen", "os.exec", "os.posix_spawn", "os.system"):
        RECORD.append((event, " ".join(str(a) for a in (args[1] if event != "os.system" else args))))


sys.addaudithook(_audit)

# The station files of the installed radio (values): the PTT line is the station's, as an installation leaves it.
CARDS = ("CODEC", "Device", "Mic")   # card0, card1, card2; Mic has no playback stream
READ_ONLY_API = {"setup_status", "status", "keying_settings", "channels_list", "book_list", "identity_get",
                 "receivers_status", "settings_get", "steps"}
KEYING_WORDS = ("send", "transmit", "bench", "key_", "ptt_test", "tx_", "step_run", "tune")


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def core_binary():
    path = os.environ.get("GALE_REHEARSE_CORE")
    if path and os.access(path, os.X_OK):
        return str(Path(path).resolve())
    if os.environ.get("HARNESS_UNIT_DIR"):
        raise AssertionError("GALE_REHEARSE_CORE names no built appliance-core: this step cannot run")
    raise unittest.SkipTest("set GALE_REHEARSE_CORE to a built appliance-core")


class SoundCard(unittest.TestCase):
    def setUp(self):
        binary = core_binary()
        # gale-key refuses a radio table that is writable by group or others: make the test files as an installation
        # does, whatever umask the person who runs the test has (002 gives group-writable files).
        self.addCleanup(os.umask, os.umask(0o022))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        for sub in ("state", "db", "gale", "etc", "values", "root"):
            (self.home / sub).mkdir()
        self.state, self.top = str(self.home / "state"), str(self.home / "values")
        self.root = str(self.home / "root")
        self.etc = self.root + ri.ETC
        self.out, self.commands, self.systemctls, self.events = [], [], [], []
        self.real_api = sv.api
        self.recording = False
        port = free_port()
        for edit in (patch.dict(os.environ, {"HOME": str(self.home)}),
                     patch.multiple(sv, GALE_DIR=str(self.home / "gale"), CONF=str(self.home / "appliance.conf"),
                                    ETC=self.etc, API_PORT=port),
                     patch.object(sv, "api", self.api),
                     # create=True: review.system and review.radio_host exist only from 0f123c9 on. Without it the
                     # test cannot start on the parent (AttributeError in setUp) and its red would prove nothing.
                     patch.object(review, "system", lambda: ri.System(self.root), create=True),
                     patch.object(review, "radio_host", lambda state: station_radio.Host(
                         state, sv.REPO, root=self.root, home="/home/member", user="member"), create=True)):
            edit.start()
            self.addCleanup(edit.stop)
        cmd = [binary, "--db-dir", str(self.home / "db"), "--api-port", str(port), "--web-port", str(free_port()),
               "--loopback-pair", "TESTA,TESTB", "--loopback-bps", "0", "--gale-dir", str(self.home / "gale"),
               "--services-dir", str(ROOT / "plans/services"), "--services-unlocked"]
        self.core = subprocess.Popen(cmd, cwd=self.home, env={**os.environ, "HOME": str(self.home)},
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(self.stop_core)
        for _ in range(100):
            self.assertIsNone(self.core.poll(), "the test core stopped")
            try:
                self.real_api({"cmd": "setup_status"})
                break
            except (OSError, sv.Refused):
                time.sleep(0.1)
        else:
            self.fail("the test core did not start")
        self.build_installed_radio()
        # The values are applied to the real core, as the installation does. The core stays in radio silence.
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(sv.core(self.files, self.state), 0)
        self.assertIs(self.real_api({"cmd": "status"}).get("emcon"), True, "the core must start in radio silence")

    def stop_core(self):
        self.core.terminate()
        try:
            self.core.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.core.kill()
            self.core.wait()

    # ---- the station: values, installed files, and made-up cards (see the LIMITS in the docstring)

    def card(self, number, name, playback=True):
        top = Path(self.root, f"proc/asound/card{number}")
        for sub in ("pcm0c", *(("pcm0p",) if playback else ())):
            (top / sub).mkdir(parents=True)
        (top / "id").write_text(name + "\n")
        (top / "usbid").write_text("0000:0000\n")
        os.symlink(top, Path(self.root, "proc/asound", name))

    def put(self, path, text):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text(text)

    def build_installed_radio(self):
        self.card(0, "CODEC")
        self.card(1, "Device")
        self.card(2, "Mic", playback=False)
        model = ri.pick_model(ri.load_models(), "ft897d")
        self.radio = model["radio"]
        table = ri.build_table(model, self.radio, "/dev/serial/by-id/usb-X-if00-port0",
                               "/dev/serial/by-id/usb-X-if01-port0", True, False, None, "CODEC")
        a = {"home": "/home/member", "user": "member", "group": "member", "uid": 1000, "card": "CODEC",
             "audio_group": "audio", "terminal": "test", "core_port": None, "ptt_line": "rts", "ptt_port": None,
             "outbox": None}
        self.put(self.etc + "/radios.json", ri.jdump(table).decode())
        self.put(self.etc + "/gale-key.conf", ri.render_key_conf(a).decode())
        self.unit_file = self.root + ri.UNITS + "/gale-rx.service"
        self.put(self.unit_file, ri.render_rx_unit(a).decode())
        self.record = os.path.join(self.state, "installed.record")
        self.put(self.record, f"file {'0' * 64}  {ri.UNITS}/gale-rx.service\nunit gale-rx.service enabled")
        self.put(os.path.join(self.state, "radio-side.done"), "done\n")  # the radio side was installed by the installer
        self.files = {"appliance.conf": "station = TESTA\n", "radios.json": ri.jdump(table).decode(),
                      "gale-key.conf": "ptt-line = rts\naudio-card = CODEC\n", "core-settings.conf": "ptt-line = RTS\n"}
        for rel, text in self.files.items():
            self.put(os.path.join(self.top, rel), text)

    # ---- recording wrappers that pass everything on

    def api(self, req):
        """sv.api: the real core answers. The command is recorded while an operation runs."""
        if self.recording:
            self.commands.append(req["cmd"])
        return self.real_api(req)

    def systemctl(self, *args, root=False):
        self.systemctls.append(args)
        if args[:1] != ("show",) or root:
            self.fail(f"the sound card change called systemctl {' '.join(args)}")
        return 0, "LoadState=loaded\nActiveState=inactive\nUnitFileState=disabled\nMainPID=0\n"

    @contextlib.contextmanager
    def observed(self):
        global RECORD
        RECORD, self.recording = [], True
        try:
            yield
        finally:
            self.events += RECORD
            RECORD, self.recording = None, False

    # ---- the operator's steps

    def installed(self):
        return [Path(p).read_text() for p in (self.etc + "/radios.json", self.etc + "/gale-key.conf", self.unit_file)]

    def values(self):
        return {rel: Path(self.top, rel).read_text() for rel in self.files}

    def text(self):
        return " ".join("\n".join(self.out).split())

    def choose_card(self, name, *answers):
        """Station Setup: the row "Radio sound card", the card chosen by name, then the answers (Y to save)."""
        left = list(answers)
        found = sorted(CARDS)
        number = str(1 + found.index(name)) if name else ""
        left.insert(0, number)

        def read(prompt):
            self.out.append(prompt)
            return left.pop(0) if left else ""
        screen = gs.Screen(read, self.out.append)
        editor = op.Editor(gs.Folder(self.top), screen, core=self.api, state=self.state,
                           system=ri.System(self.root), systemctl=self.systemctl)
        rows = [action for label, _, action in editor.items() if label == "Radio sound card"]
        self.assertEqual(len(rows), 1, "the row Radio sound card is offered for an installed radio")
        with self.observed():
            rows[0]()
        self.assertEqual(left, [], self.text())
        return editor

    def review(self, *answers):
        """station_review.main: the review of the operator's installation, with the answers to its questions."""
        left, output = list(answers), io.StringIO()
        with patch("builtins.input", lambda prompt="": (print(prompt), left.pop(0))[1]), \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(output), self.observed():
            code = review.main(self.top, self.state)
        self.assertEqual(left, [], output.getvalue())
        return code, " ".join(output.getvalue().split())

    def core_facts(self):
        """What the real core says about the station."""
        status, setup = self.real_api({"cmd": "status"}), self.real_api({"cmd": "setup_status"})
        return {"call": setup.get("call"), "setup_needed": setup.get("setup_needed"), "emcon": status.get("emcon"),
                "training": status.get("training"),
                "ptt_line": (self.real_api({"cmd": "keying_settings"}).get("keying") or {}).get("ptt_line")}

    def antenna_hash(self):
        """The hash of the antenna setup to which the confirmation of DUMMY LOAD is tied (tools/radio_mode.py)."""
        digest, why = radio_mode.current_antenna_hash(self.etc + "/radios.json", self.etc + "/channels", os.getuid(),
                                                      radio=self.radio)
        self.assertIsNotNone(digest, why)
        return digest

    def expected_after(self, before, new):
        table, key, unit = before
        table = json.loads(table)
        rows = [r for r in table["patchConnectionsTable"] if str(r.get("patchPortB")).startswith("audio:")]
        self.assertEqual(len(rows), 1)
        rows[0]["patchPortB"] = f"audio:{new}"
        return (table, key.replace("audio-card = CODEC", f"audio-card = {new}"),
                unit.replace("=CODEC\n", f"={new}\n").replace("asound/CODEC/", f"asound/{new}/"))

    # ---- what was observed: no serial port, nothing keyed

    def assert_quiet(self, before_core):
        devices = [p for kind, p in self.events if kind == "open" and p.startswith(DEVICE_PREFIXES)]
        self.assertEqual(devices, [], "a serial port or sound device was opened")
        programs = [p for kind, p in self.events if kind != "open"
                    and os.path.basename(p.split()[0] if p.split() else "") in BANNED_PROGRAMS]
        self.assertEqual(programs, [], "a program that starts, stops or probes something was run")
        odd = [c for c in self.commands if c not in READ_ONLY_API or any(w in c for w in KEYING_WORDS)]
        self.assertEqual(odd, [], "the core was sent an order that is not a question")
        fds = []
        for fd in Path(f"/proc/{self.core.pid}/fd").iterdir():
            with contextlib.suppress(OSError):
                fds.append(os.readlink(fd))
        self.assertEqual([p for p in fds if p.startswith(DEVICE_PREFIXES)], [], "the core holds a serial or sound device")
        after = self.core_facts()
        self.assertIs(after["emcon"], True, "radio silence (EMCON) was left")
        self.assertEqual(after, before_core, "the core's own state changed")
        rows = self.real_api({"cmd": "receivers_status"}).get("radios") or []
        self.assertEqual([r.get("radio") for r in rows if r.get("keyed")], [], "a radio is keyed")

    # ---- the five things of the issue

    def test_only_the_card_changes_after_the_y_of_the_installation(self):
        """1. Station Setup saves the card in the values only; the installed radio changes at the Y of the review, and
        in it only the card differs: every other value, of the files and of the core, is the same."""
        installed, values, core = self.installed(), self.values(), self.core_facts()
        editor = self.choose_card("Device", "Y")
        self.assertIn("Sound card: CODEC -> Device", self.text())  # station_setup.py sound_card()
        self.assertEqual(self.installed(), installed, "the installed files stay until the Y of the installation")
        new_values = self.values()
        self.assertEqual({k: v for k, v in new_values.items() if k != "gale-key.conf" and k != "radios.json"},
                         {k: v for k, v in values.items() if k != "gale-key.conf" and k != "radios.json"})
        self.assertEqual(new_values["gale-key.conf"], values["gale-key.conf"].replace("CODEC", "Device"))
        table = json.loads(new_values["radios.json"])
        self.assertEqual(table, self.expected_after(self.installed(), "Device")[0])
        self.assertIsNotNone(editor.radio_not_installed(), "the setup says that the radio is not installed yet")
        code, out = self.review("Y")
        self.assertIn(code, (0, 10), out)  # 0, or 10 when a restart of the units is asked: both mean applied
        self.assertIn("Change the sound card of the radio: CODEC to Device", out)  # station_review.py Review.radio_line
        self.assertLess(out.index("Change the sound card"), out.index("Type Y to apply"))
        table, key, unit = self.installed()
        want_table, want_key, want_unit = self.expected_after(installed, "Device")
        self.assertEqual(json.loads(table), want_table)  # only patchPortB of the audio row differs
        self.assertEqual(key, want_key)
        self.assertEqual(unit, want_unit)
        self.assertIn(hashlib.sha256(unit.encode()).hexdigest(), Path(self.record).read_text())
        self.assertTrue(hasattr(sv, "open_card_change"), "the program keeps a marker of a change that is not complete")
        self.assertIsNone(sv.open_card_change(self.state), "the change is complete: its marker is gone")
        self.assertIsNone(editor.radio_not_installed())
        self.assert_quiet(core)

    def test_without_the_y_the_installed_files_stay(self):
        installed, core = self.installed(), self.core_facts()
        self.choose_card("Device", "Y")
        code, out = self.review("N")
        self.assertEqual(code, 2, out)
        self.assertEqual(self.installed(), installed)
        self.assert_quiet(core)

    def test_a_card_that_cannot_record_and_play_is_refused_with_the_remedy(self):
        """2. Mic has a capture stream and no playback stream. The refusal of station_setup.py sound_card():
        'NOT ACCEPTED: the card Mic is not a USB card with an input and an output.' and 'WHAT TO DO: connect the USB
        sound card of the radio interface. It must have an input and an output. ...'. Nothing is saved."""
        values, installed = self.values(), self.installed()
        self.choose_card("Mic")  # then Enter (no change) at the list that comes again
        text = self.text()
        self.assertIn("NOT ACCEPTED: the card Mic is not a USB card with an input and an output.", text)
        self.assertIn("WHAT TO DO: connect the USB sound card of the radio interface. It must have an input and an "
                      "output.", text)
        self.assertNotIn("Sound card: CODEC -> Mic", text)
        self.assertEqual(self.values(), values, "nothing was saved")
        self.assertEqual(self.installed(), installed)

    def test_a_card_that_is_gone_at_the_installation_is_refused(self):
        """3. The card is chosen, then it is pulled out: the review refuses it at the Y and changes nothing."""
        installed, core = self.installed(), self.core_facts()
        self.choose_card("Device", "Y")
        os.unlink(Path(self.root, "proc/asound/Device"))  # the card goes
        code, out = self.review()
        self.assertEqual(code, 2, out)
        self.assertIn("is not connected", out)  # station_review.py: "The sound card Device is not connected, or ..."
        self.assertEqual(self.installed(), installed)
        self.assert_quiet(core)

    def test_no_serial_port_is_opened_and_nothing_is_keyed(self):
        """4. The whole change (choose, save, review, Y, apply), observed: no open of /dev/tty*, /dev/serial or a
        sound device by this process or by the core, no systemctl, sudo or probe, only questions to the core, radio
        silence still on, no radio keyed."""
        core = self.core_facts()
        self.assertIs(core["emcon"], True)
        self.choose_card("Device", "Y")
        code, out = self.review("Y")
        self.assertIn(code, (0, 10), out)
        # The observation must see something, or "nothing opened" proves nothing: it sees the file that is written.
        self.assertTrue([p for kind, p in self.events if kind == "open" and p.endswith("gale-key.conf")],
                        "the audit hook did not see the open of gale-key.conf")
        self.assertIn("This step starts no program that transmits and gives no permission to transmit.", out)
        self.assert_quiet(core)

    def confirm_dummy_load(self, marker):
        """The confirmation file, as the bench step writes it (gale_key.approve, step dummy_load): the antenna setup read
        from the station's tables, interlock_text(now, ATTESTED, antenna), written by write_whole. Not the bench step."""
        antenna, why = gale_key.antenna_now(self.etc + "/radios.json", self.etc + "/channels")
        self.assertIsNone(why)
        gale_key.write_whole(marker, gale_key.interlock_text(gale_key.utc_now(), gale_key.ATTESTED, antenna))

    def test_dummy_load_must_be_confirmed_again(self):
        """5. The confirmation of DUMMY LOAD holds for an antenna setup (tools/radio_mode.py). The sound card is part
        of it (the patch row of the radio). The program's own check, gale_key.check_interlock, accepts a confirmation made
        before the change, and refuses it after the Y with radio_mode.ANTENNA_CHANGED; a new confirmation holds again.
        The review says what to do: CARD_STEPS, with 'confirm DUMMY LOAD again'. The bench step is not run (LIMITS)."""
        marker = str(self.home / "tx" / gale_key.INTERLOCK_NAME)
        with patch.object(gale_key, "FAKES", True), patch.object(gale_key, "HOST_CONF", self.etc + "/gale-key.conf"), \
                patch.dict(os.environ, {"GALE_KEY_TEST_MARKER_UID": str(os.getuid())}):
            def check():
                return gale_key.check_interlock(marker, True, radio_table=self.etc + "/radios.json",
                                                channels_dir=self.etc + "/channels")
            self.confirm_dummy_load(marker)
            self.assertIsNone(check(), "a confirmation made before the change holds before it")
            confirmed = self.antenna_hash()
            self.choose_card("Device", "Y")
            self.assertEqual(self.antenna_hash(), confirmed, "nothing of the installed radio changes before the Y")
            self.assertIsNone(check(), "nothing changes before the Y: the confirmation still holds")
            code, out = self.review("Y")
            self.assertIn(code, (0, 10), out)
            self.assertNotEqual(self.antenna_hash(), confirmed, "the DUMMY LOAD confirmation must not hold any more")
            self.assertTrue(os.path.isfile(marker), "the confirmation file is still there: it is the antenna that differs")
            with self.assertRaises(gale_key.Interlock) as refused:
                check()
            self.assertEqual(str(refused.exception), radio_mode.ANTENNA_CHANGED)
            self.confirm_dummy_load(marker)
            self.assertIsNone(check(), "a new confirmation holds for the new card")
        steps = ("DO NOT TRANSMIT ON THE AIR before these steps are done, in this order:",
                 "1. Connect the radio to a dummy load. Restart the computer.",
                 "3. On the STEPS screen, confirm DUMMY LOAD again.",
                 '4. In Station Setup, select "Test the transmitter into the dummy load". It must pass.')
        for step in steps:
            self.assertIn(step, out)
        at = [out.index(s) for s in steps]  # station_review.py CARD_STEPS, matched as the script says it
        self.assertEqual(at, sorted(at))
        self.assertLess(out.index("Change the sound card"), at[0])
        self.assertLess(at[-1], out.index("Type Y to apply"))


if __name__ == "__main__":
    unittest.main()
