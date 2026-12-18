#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""The radio walk of a tester station (issue #169): tools/station_char.py record LABEL walk --ssh, and
tools/radio_walk.py, which it runs on the station. Proved end to end against the simulator.

  python3 -I -m unittest discover -s tests -p test_radio_walk.py

No station, no radio and no ssh: the remote steps are a stand-in that does on this host what the ssh and scp steps
do on the station. It makes the scratch under this checkout's .t/, copies the same files there, and runs
radio_walk.py from that copy with python3 -I and --test-fakes. The radio is SimCIV at the IC-746PRO's address on a
pty (tests/radio_sims.py PtyRadio). The PTT port is gale-key's fake, a plain file of line changes, and aplay is a
fake. The frequencies are made-up test values, and no call is written anywhere.
"""
import io
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import unittest.mock

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(REPO, "tools"))
sys.path.insert(0, HERE)

import radio_walk  # noqa: E402
import station_char as sc  # noqa: E402
from radio_sims import PtyRadio, SimCIV, SimPCR  # noqa: E402
from test_station_char import LABEL, NOW, full_profile  # noqa: E402

SCRATCH = os.path.join(REPO, ".t")
HZ1 = 7_123_450   # made up: any HF dial
HZ2 = 14_070_000  # made up: its 3 kHz passband inside the amateur table's 20 m data segment
SAVED = 10_142_000  # made up: where the radio was before the walk
OUT_OF_SEGMENT = 14_234_560  # the FT-897D manual's example dial: outside every data segment
DEVICE = "plughw:CARD=Walk,DEV=0"


class NakNthMode(SimCIV):
    """SimCIV that NAKs one mode set (the nth): a radio that refuses DIG once, then works again."""

    def __init__(self, nth, **kw):
        super().__init__(**kw)
        self.nth, self.mode_sets = nth, 0

    def handle(self, f):
        if len(f) > 5 and f[2] == self.addr and f[4] == 0x06:
            self.mode_sets += 1
            if self.mode_sets == self.nth:
                return (f if self.echo else b"") + self.answer([0xFA])
        return super().handle(f)


class LocalRemote:
    """record walk's remote steps on this host: make, send, run and remove, as walk_ssh does them on the station.
    calls: the steps in the order they ran."""

    def __init__(self, base, env, mangle=None):
        self.base, self.env, self.calls, self.mangle = base, env, [], mangle
        self.rdir = None

    def make(self):
        self.calls.append("make")
        import secrets
        self.rdir = os.path.join(self.base, "gale-walk." + secrets.token_hex(4))  # as mktemp's XXXXXX: alphanumeric
        os.mkdir(self.rdir, 0o700)
        os.mkdir(os.path.join(self.rdir, "tools"))
        os.mkdir(os.path.join(self.rdir, "radios"))
        return self.rdir

    def send(self, paths, remote, sub):
        self.calls.append(f"send {sub}")
        for p in paths:
            shutil.copy(p, os.path.join(remote, sub))
        return 0

    def run(self, remote, data_file, job):
        self.calls.append("run")
        self.job = json.loads(job)
        p = subprocess.run([sys.executable, "-I", f"tools/{sc.WALK_TOOL}.py", "--data-file", f"radios/{data_file}",
                            "--test-fakes"], cwd=remote, input=job, capture_output=True, text=True, timeout=120,
                           env=self.env)
        self.stderr = p.stderr
        out = self.mangle(p.stdout) if self.mangle else p.stdout
        return p.returncode, out

    def remove(self, remote):
        self.calls.append("remove")
        shutil.rmtree(remote)
        return 0

    def steps(self):
        return {"make": self.make, "send": self.send, "run": self.run, "remove": self.remove}


def tester_profile(cat_port, ptt_port):
    """A tester station with an IC-746PRO on a USB CI-V cable, a by-id PTT port and its own sound card."""
    p = full_profile()
    p["pc"].update(kind="raspberry-pi", arch="aarch64", data_store="no")
    p["cat"].update(interface="usb-serial", port=cat_port)
    p["ptt"].update(method="rts", port=ptt_port)
    p["sound_card"].update(kind="usb-other", device=DEVICE)
    p["radio"].update(make="Icom", model="IC-746PRO", family="icom-civ", data_file="ic746pro.json")
    p["receiver"]["kind"] = "none"
    p["access"] = {"ssh_host": "walk-test-station"}
    return p


class WalkBase(unittest.TestCase):
    sim_class = SimCIV
    sim_kw = {}

    def setUp(self):
        os.makedirs(SCRATCH, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=SCRATCH, prefix="radio-walk-")
        self.addCleanup(self.tmp.cleanup)
        self.root = os.path.join(self.tmp.name, "stations")
        self.station = os.path.join(self.tmp.name, "station")
        os.makedirs(self.station)
        self.sim = self.make_sim()
        self.radio = PtyRadio(self.sim)
        self.addCleanup(self.radio.close)
        self.ptt = os.path.join(self.tmp.name, "ptt.fake")
        open(self.ptt, "w").close()
        self.aplay = os.path.join(self.tmp.name, "aplay")
        self.set_aplay(0)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("GALE_", "GKWD_"))}
        env.update(GALE_KEY_APLAY=self.aplay, TMPDIR=os.path.join(self.tmp.name))
        self.remote = LocalRemote(self.station, env)
        self.lines = []
        self.assertEqual(sc.main(["--private-root", self.root, "new", LABEL], out=self.lines.append), 0)
        self.profile = tester_profile(self.radio.path, self.ptt)
        sc.write_private(os.path.join(self.root, LABEL, "profile.json"), self.profile)

    def make_sim(self):
        return self.sim_class(addr=0x66, freq=SAVED, **self.sim_kw)

    def set_aplay(self, code):
        with open(self.aplay, "w") as f:
            f.write(f"#!/bin/sh\nexit {code}\n")
        os.chmod(self.aplay, 0o700)

    def walk(self, hz=(HZ1, HZ2), **kw):
        return sc.cmd_record_walk(self.root, LABEL, " ".join(map(str, hz)) + "\n", self.lines.append,
                                  remote=self.remote.steps(), now=NOW, commit="test", **kw)

    def results(self):
        with open(os.path.join(self.root, LABEL, "results.json")) as f:
            return json.load(f)

    def keyed(self):
        """[(rts, dtr)] of the fake PTT port's line changes after its open."""
        with open(self.ptt) as f:
            rows = [json.loads(x) for x in f if x.strip()]
        return [(r["ev"], r["rts"], r["dtr"]) for r in rows]

    def civ(self):
        """The CI-V commands sent to the radio, in order."""
        return [f[4] for f in self.sim.frames if len(f) > 5 and f[2] == 0x66]

    def assert_no_frequency(self):
        res = self.results()
        for row in res["rows"].values():  # a row's commit is the checkout's git SHA, which may hold five digits
            row["commit"] = None
        text = "\n".join(self.lines) + json.dumps(res)
        for hz in (HZ1, HZ2, SAVED):
            for form in (str(hz), f"{hz / 1e6:.3f}", f"{hz / 1e3:g}"):
                self.assertNotIn(form, text)
        self.assertIsNone(re.search(r"\d{5,}", text), text)
        self.assertNotIn(self.radio.path, text)
        self.assertNotIn(self.ptt, text)
        self.assertNotIn(DEVICE, text)

    def assert_station_clean(self):
        self.assertEqual(self.remote.calls[-1], "remove")
        self.assertEqual(os.listdir(self.station), [], "the station's scratch is gone")
        self.assertNotIn(0x1C, self.civ(), "never a transmit command")
        self.assertFalse(any(0xBE in f for f in self.sim.frames))


class WalkPass(WalkBase):
    def test_every_step_in_order_and_the_dial_restored(self):
        rc = self.walk()
        self.assertEqual(rc, 0, (self.lines, getattr(self.remote, "stderr", "")))
        self.assertEqual(self.remote.calls, ["make", "send tools", "send radios", "run", "remove"])
        # identify: two reads (the saved dial, then radio_identify's); DIG on each frequency (set, set mode, read);
        # the restore (set, set mode, read). No data command: the file names none.
        self.assertEqual(self.civ(), [0x03, 0x04, 0x03, 0x04, 0x05, 0x06, 0x03, 0x04, 0x05, 0x06, 0x03, 0x04,
                                      0x05, 0x06, 0x03, 0x04])
        sets = [f for f in self.sim.frames if f[4] == 0x05]
        import radio_drivers
        self.assertEqual([bytes(f[5:10]) for f in sets], [radio_drivers.civ_bcd(h, 5) for h in (HZ1, HZ2, SAVED)])
        self.assertEqual((self.sim.freq, self.sim.mode), (SAVED, 0x01), "the saved dial is back")
        ev = self.keyed()
        self.assertEqual(ev, [("open", 1, 1), ("clear", 0, 0), ("termios", 0, 0), ("assert-rts", 1, 0),
                              ("clear", 0, 0), ("close", 0, 0)], "held, keyed on RTS once, unkeyed, both lines low")
        rows = self.results()["rows"]
        self.assertEqual(rows["radio_identify"]["status"], "pass")
        self.assertEqual(rows["ptt"]["status"], "pass")
        self.assertEqual(rows["radio_identify"]["script"], f"walk (python3 -I {sc.WALK_SCRIPT})")
        self.assertEqual({r["label"]: r["value"] for r in rows["radio_identify"]["results"]},
                         {"walk identify": "pass", "walk DIG set and read back": "pass", "walk restore": "pass"})
        self.assertIn("exited 0; identify pass, dig pass, key pass, restore pass", self.lines[-1])
        self.assert_no_frequency()
        self.assert_station_clean()
        self.assertEqual(set(self.remote.job["hz"]), {HZ1, HZ2})  # the job carries them; nothing prints them

    def test_the_cli_reads_stdin_and_returns_the_walks_code(self):
        # repo_commit pinned: a real commit hash may hold five digits in a row, which assert_no_frequency refuses
        with unittest.mock.patch.object(sc, "walk_ssh", lambda host: self.remote.steps()), \
                unittest.mock.patch.object(sc, "repo_commit", lambda paths: "test"):
            rc = sc.main(["--private-root", self.root, "record", LABEL, "walk", "--ssh"], out=self.lines.append,
                         stdin=io.StringIO(f"{HZ1}\n{HZ2}\n"))
        self.assertEqual(rc, 0, self.lines)
        self.assert_no_frequency()

    def test_overrides_and_old_instances(self):
        """--ptt-port and --audio-device override the profile; an instance made before the fields uses them."""
        del self.profile["ptt"]["port"], self.profile["sound_card"]["device"]
        sc.write_private(os.path.join(self.root, LABEL, "profile.json"), self.profile)
        with self.assertRaisesRegex(sc.Refused, "ptt.port is unknown"):
            self.walk()
        self.assertEqual(self.remote.calls, [])
        self.assertEqual(self.walk(ptt_port=self.ptt, audio_device=DEVICE), 0, self.lines)
        self.assertEqual((self.remote.job["ptt_port"], self.remote.job["audio_device"]), (self.ptt, DEVICE))


class WalkIdentifyFails(WalkBase):
    sim_kw = {"mute": True}

    def test_nothing_set_nothing_keyed_nothing_to_restore(self):
        rc = self.walk()
        self.assertEqual(rc, 1)
        st = {s: self.results()["rows"][r]["status"] for s, r in (("identify", "radio_identify"),)}
        self.assertEqual(st, {"identify": "fail"})
        self.assertEqual(self.sim.sets, 0)
        self.assertEqual(self.results()["rows"]["ptt"]["status"], "not run", "the ptt row is left as it was")
        self.assertNotIn("assert-rts", [e for e, _, _ in self.keyed()])
        self.assertIn("identify fail, dig not run, key not run, restore not run", self.lines[-1])
        self.assert_no_frequency()
        self.assert_station_clean()


class WalkDigFails(WalkBase):
    sim_class = NakNthMode
    sim_kw = {"nth": 2}  # DIG on the second frequency is refused

    def test_the_dial_is_restored_after_the_failure_and_nothing_keys(self):
        rc = self.walk()
        self.assertEqual(rc, 1)
        rows = self.results()["rows"]
        got = {r["label"]: r["value"] for r in rows["radio_identify"]["results"]}
        self.assertEqual((got["walk identify"], got["walk DIG set and read back"], got["walk restore"]),
                         ("pass", "fail", "pass"))
        self.assertIn("NAK", got["walk DIG set and read back why"])
        self.assertEqual(rows["radio_identify"]["status"], "fail")
        self.assertEqual(rows["ptt"]["status"], "not run")
        self.assertNotIn("assert-rts", [e for e, _, _ in self.keyed()], "nothing keyed")
        self.assertEqual((self.sim.freq, self.sim.mode), (SAVED, 0x01), "the saved dial is back")
        self.assert_no_frequency()
        self.assert_station_clean()


class WalkKeyFails(WalkBase):
    def test_a_failed_key_unkeys_and_restores(self):
        self.set_aplay(1)
        rc = self.walk()
        self.assertEqual(rc, 1, self.lines)
        rows = self.results()["rows"]
        self.assertEqual(rows["ptt"]["status"], "fail")
        self.assertIn("player exited 1", {r["label"]: r["value"] for r in rows["ptt"]["results"]}
                      ["walk key into the dummy load why"])
        self.assertEqual(self.keyed()[-1][1:], (0, 0), "both lines low")
        self.assertEqual((self.sim.freq, self.sim.mode), (SAVED, 0x01), "the saved dial is back")
        self.assertIn("key fail, restore pass", self.lines[-1])
        self.assert_no_frequency()
        self.assert_station_clean()


class WalkRefusals(WalkBase):
    def assert_refused(self, why, untouched=True, **kw):
        before = self.results()
        with self.assertRaisesRegex(sc.Refused, why):
            self.walk(**kw)
        self.assertEqual(self.results(), before, "nothing recorded")
        if untouched:
            self.assertEqual(self.sim.sets, 0)

    def test_the_frequencies(self):
        for hz, why in (((HZ1,), "two frequencies"), ((HZ1, HZ1), "must differ"), ((HZ1, 50_100_000), "not HF"),
                        ((HZ1, OUT_OF_SEGMENT), "the key's frequency .*data segments")):
            self.assert_refused(why, hz=hz)
        self.assertEqual(self.remote.calls, [], "refused before any ssh")
        self.assert_refused("two frequencies", hz=("7.1", HZ2))

    def test_the_checklist_conditions(self):
        for field, value, why in (("dummy_load.present", "no", "no dummy load"),
                                  ("grant.status", "declined", "grant of authority"),
                                  ("ptt.method", "vox", "RTS or DTR"), ("radio.data_file", "none", "no data file")):
            p = json.loads(json.dumps(self.profile))
            group, key = field.split(".")
            p[group][key] = value
            if field == "radio.data_file":
                p["radio"]["family"] = "none"
            sc.write_private(os.path.join(self.root, LABEL, "profile.json"), p)
            self.assert_refused(why)
        self.assertEqual(self.remote.calls, [])

    def test_the_station_refuses(self):
        """The station's own preflight: a PTT port that is neither the SCU-17's fixed name nor a by-id link is
        refused there (gale_key.check_ptt_port), exit 2, nothing recorded, nothing opened, the scratch removed."""
        self.profile["ptt"]["port"] = "/dev/null"
        sc.write_private(os.path.join(self.root, LABEL, "profile.json"), self.profile)
        try:
            sc.cmd_record_walk(self.root, LABEL, f"{HZ1} {HZ2}", self.lines.append, remote=self.remote.steps(),
                               now=NOW, commit="test")
            self.fail("not refused")
        except sc.Refused as e:
            why = str(e)
        self.assertIn("the walk refused on the station", why)
        self.assertIn("only the fixed name", why)
        self.assertNotIn("/dev/null", why, "the port is the profile's, private")
        self.assertEqual(self.sim.frames, [], "the radio was never opened")
        self.assertEqual(self.remote.calls, ["make", "send tools", "send radios", "run", "remove"])
        self.assertEqual(os.listdir(self.station), [])

    def test_no_result_line_records_nothing(self):
        self.remote.mangle = lambda out: ""
        self.assert_refused("no result line", untouched=False)  # the walk ran; its result did not come back
        self.assertEqual(self.sim.freq, SAVED, "and restored the dial")
        self.assertEqual(os.listdir(self.station), [])

    def test_the_cli(self):
        rc = sc.main(["--private-root", self.root, "record", LABEL, "walk"], out=self.lines.append,
                     stdin=io.StringIO(f"{HZ1} {HZ2}"))
        self.assertEqual(rc, 2)
        self.assertIn("--ssh", self.lines[-1])
        rc = sc.main(["--private-root", self.root, "record", LABEL, "pc", "--ptt-port", "x"], out=self.lines.append)
        self.assertEqual(rc, 2)
        self.assertIn("record walk only", self.lines[-1])


class StationSide(unittest.TestCase):
    """tools/radio_walk.py's own preflight."""

    def test_pyserial_missing_is_exit_2_and_nothing_opened(self):
        job = {k: None for k in radio_walk.JOB_KEYS}
        with unittest.mock.patch.dict(sys.modules, {"serial": None}):
            code, steps, refused = radio_walk.walk(job, os.path.join(REPO, "plans", "radios", "ic746pro.json"),
                                                   opener=lambda s, p: self.fail("opened"))
        self.assertEqual(code, 2)
        self.assertIn("pyserial is not installed", refused)
        self.assertTrue(all(steps[s]["status"] == "not run" for s in radio_walk.STEPS))

    def test_one_line_out_and_no_value_of_the_job(self):
        out = io.StringIO()
        job = {"cat_port": "/dev/serial/by-id/usb-SECRET-if00-port0", "ptt_port": "/dev/serial/by-id/usb-SECRET2",
               "ptt_line": "rts", "audio_device": DEVICE, "hz": [HZ1, HZ2], "tone_hz": 1000.0, "tone_s": 5.0,
               "tone_dbfs": -10.0}
        rc = radio_walk.main(["--data-file", os.path.join(REPO, "plans", "radios", "ic746pro.json")],
                             stdin=io.StringIO(json.dumps(job)), out=out)
        self.assertEqual(rc, 2)
        line = out.getvalue()
        self.assertEqual(len(line.splitlines()), 1)
        doc = json.loads(line)
        self.assertEqual(doc["exit"], 2)
        for v in ("SECRET", str(HZ1), str(HZ2)):
            self.assertNotIn(v, line)

    def test_the_copied_tools_are_the_closure(self):
        files = sc.walk_files()
        self.assertIn("tools/radio_walk.py", files)
        for m in ("radio_identify", "radio_drivers", "cat_guard", "gale_rx", "gale_key", "eng_gates"):
            self.assertIn(f"tools/{m}.py", files)
        self.assertNotIn("tools/station_char.py", files)


# ---------------------------------------------------------------- the receive-only walk (issue #172)

FAKE_ARECORD = r'''#!/usr/bin/env python3
# A fake arecord: -d N FILE writes N s of a steady tone as a 48 kHz mono WAV at once; without -d, a raw stream on
# stdout, paced to real time, until terminated.
import math, os, signal, struct, sys, time, wave
a = sys.argv[1:]
amp = int(os.environ.get("FAKE_ARECORD_AMP", "3000"))
def tone(n, k0=0):
    return b"".join(struct.pack("<h", int(amp * math.sin(2 * math.pi * 1000 * (k0 + k) / 48000))) for k in range(n))
if os.environ.get("FAKE_ARECORD_EXIT"):
    sys.exit(int(os.environ["FAKE_ARECORD_EXIT"]))
if "-d" in a:
    n = int(a[a.index("-d") + 1]) * 48000
    with wave.open(a[-1], "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(48000); w.writeframes(tone(n))
    sys.exit(0)
signal.signal(signal.SIGTERM, lambda *x: sys.exit(0))
t0, done = time.monotonic(), 0
while True:
    due = int((time.monotonic() - t0) * 48000) - done
    if due > 0:
        sys.stdout.buffer.write(tone(due, done)); sys.stdout.buffer.flush(); done += due
    time.sleep(0.005)
'''


class RxWalkBase(WalkBase):
    """The receive-only walk on SimPCR (a set-only IC-PCR2500) on a pty. arecord is a fake on PATH; ale-rx is a fake
    the walk is given, copied beside it as the station's build would be."""
    sim_kw = {}
    words = 2
    ale_rx_exit = 0
    ptt_method = "none"
    rx_env = {}

    def setUp(self):
        for k, v in (("RX_WALK_AUDIO_S", 1), ("RX_WALK_TUNES", 4), ("RX_WALK_DWELL_S", 0.25)):
            patcher = unittest.mock.patch.object(sc, k, v)
            patcher.start()
            self.addCleanup(patcher.stop)
        super().setUp()
        bindir = os.path.join(self.tmp.name, "bin")
        os.mkdir(bindir)
        with open(os.path.join(bindir, "arecord"), "w") as f:
            f.write(FAKE_ARECORD)
        os.chmod(os.path.join(bindir, "arecord"), 0o700)
        self.ale_rx = os.path.join(self.tmp.name, "ale-rx")
        lines = "".join(f'echo \'{{"t":1.0,"type":"TO","chars":"ABC","uncorrectable":false}}\'\n' for _ in range(self.words))
        with open(self.ale_rx, "w") as f:
            f.write("#!/bin/sh\n" + lines + 'echo \'{"t":2.0,"type":"TO","chars":"XYZ","uncorrectable":true}\'\n'
                    + f"exit {self.ale_rx_exit}\n")
        os.chmod(self.ale_rx, 0o700)
        self.remote.env = dict(self.remote.env, PATH=bindir + os.pathsep + self.remote.env.get("PATH", ""),
                               **self.rx_env)
        self.profile = self.pcr_profile(self.ptt_method)
        sc.write_private(os.path.join(self.root, LABEL, "profile.json"), self.profile)

    def make_sim(self):
        return SimPCR(freq=SAVED, **self.sim_kw)

    def pcr_profile(self, ptt_method="none"):
        p = tester_profile(self.radio.path, self.ptt)
        p["radio"].update(make="Icom", model="IC-PCR2500", family="icom-pcr", data_file="pcr2500.json")
        p["ptt"]["method"] = ptt_method
        if ptt_method == "none":
            del p["ptt"]["port"]
        return p

    def walk(self, hz=(HZ1, HZ2), **kw):
        return sc.cmd_record_walk(self.root, LABEL, " ".join(map(str, hz)) + "\n", self.lines.append,
                                  remote=self.remote.steps(), now=NOW, commit="test", ale_rx=self.ale_rx, **kw)

    def pcr(self):
        """The commands sent to the radio, in order, without their LF."""
        return [bytes(f).rstrip(b"\n") for f in self.sim.frames]

    def got(self):
        return {r["label"]: r["value"] for r in self.results()["rows"]["radio_identify"]["results"]}

    def assert_station_clean(self):
        self.assertEqual(self.remote.calls[-1], "remove")
        self.assertEqual(os.listdir(self.station), [], "the station's scratch is gone")
        self.assertFalse(any(f.startswith(b"K1") for f in self.sim.frames), "never the sub receiver")
        self.assertFalse(any(0xBE in f for f in self.sim.frames))


class RxWalkPass(RxWalkBase):
    sim_kw = {"settle_s": 0.03}

    def test_every_step_in_order_and_restore_not_run(self):
        rc = self.walk()
        self.assertEqual(rc, 0, (self.lines, getattr(self.remote, "stderr", "")))
        self.assertEqual(self.remote.calls, ["make", "send tools", "send radios", "run", "remove"])
        self.assertIs(self.remote.job["receive_only"], True)
        self.assertEqual(set(self.remote.job["hz"]), {HZ1, HZ2})  # the job carries them; nothing prints them
        k0 = [b"K0" + f"{h:010d}".encode() + b"010000" for h in (HZ1, HZ2)]
        self.assertEqual(self.pcr(), [b"G300", b"H101", b"G300", b"G0?", b"J4100"] + k0 + k0 * 2,
                         "identify (the squelch opened last), set on both, 4 alternating tunes")
        got = self.got()
        self.assertEqual([k for k in got if " " not in k[len("walk "):]],
                         [f"walk {s}" for s in radio_walk.RX_STEPS], "the steps in order")
        self.assertEqual({s: got[f"walk {s}"] for s in radio_walk.RX_STEPS},
                         {"identify": "pass", "set": "pass", "audio": "pass", "measure": "pass", "scan": "not run",
                          "restore": "not run"})
        self.assertEqual(got["walk restore why"], "not run: set-only, no saved dial")
        self.assertEqual(got["walk audio words decoded"], "2", "counted; the uncorrectable one left out")
        self.assertAlmostEqual(float(got["walk audio level dBFS"]), -23.8, delta=0.5, msg="the fake's tone, 3000 peak")
        self.assertEqual(got["walk audio peak"], "3000")
        self.assertEqual((got["walk identify status frames skipped"], got["walk identify bytes resynced"]), ("0", "0"))
        self.assertEqual(got["walk measure tunes"], "4")
        self.assertEqual(got["walk measure audio settle disturbed left out"], "0", "a steady tone disturbs no dwell")
        self.assertGreater(float(got["walk measure stream level dBFS"]), radio_walk.AUDIO_FLOOR_DBFS)
        self.assertGreaterEqual(int(got["walk measure CAT p50 ms"]), 30, "the radio's delay is in the CAT time")
        self.assertLessEqual(int(got["walk measure CAT p50 ms"]), int(got["walk measure CAT p95 ms"]))
        self.assertLessEqual(int(got["walk measure CAT p95 ms"]), int(got["walk measure CAT max ms"]))
        self.assertEqual(got["walk measure audio settle tunes"], "4", "the stream covers every dwell")
        self.assertEqual(got["walk measure audio settle p95 ms"], "0", "a steady tone settles at once")
        rows = self.results()["rows"]
        self.assertEqual(rows["radio_identify"]["status"], "pass")
        self.assertEqual(rows["ptt"]["status"], "not run", "nothing keys")
        self.assertIn("receive-only radio walk on the station over ssh exited 0; identify pass, set pass, audio pass, "
                      "measure pass, scan not run, restore not run", self.lines[-1])
        self.assert_no_frequency()
        self.assert_station_clean()
        self.assertNotIn("ABC", json.dumps(self.results()), "no decoded word is recorded")

    def test_a_set_only_radio_walks_receive_only_even_with_a_ptt_line(self):
        self.profile = self.pcr_profile("rts")
        sc.write_private(os.path.join(self.root, LABEL, "profile.json"), self.profile)
        self.assertEqual(self.walk(), 0, self.lines)
        self.assertIs(self.remote.job["receive_only"], True)
        self.assertEqual(self.keyed(), [], "the PTT port was never opened")


class RxWalkAutoUpdate(RxWalkBase):
    sim_kw = {"auto_update": True}

    def test_a_radio_left_in_auto_update_walks(self):
        self.assertEqual(self.walk(), 0, (self.lines, getattr(self.remote, "stderr", "")))
        self.assertEqual(self.pcr()[:5], [b"G300", b"H101", b"G300", b"G0?", b"J4100"])
        self.assertFalse(self.sim.auto_update)
        self.assertEqual(self.sim.unsolicited, SimPCR.AUTO_STATUS_FRAMES + 1, "status frames only around G300's answer")
        self.assertEqual(self.got()["walk identify status frames skipped"], str(SimPCR.AUTO_STATUS_FRAMES))
        self.assertEqual(self.got()["walk measure tunes"], "4")
        self.assert_no_frequency()
        self.assert_station_clean()


class RxWalkNoWords(RxWalkBase):
    words = 0

    def test_no_word_is_still_a_pass(self):
        self.assertEqual(self.walk(), 0, self.lines)
        self.assertEqual(self.got()["walk audio words decoded"], "0")
        self.assert_no_frequency()


class RxWalkDecoderFails(RxWalkBase):
    ale_rx_exit = 1

    def test_ale_rx_exit_fails_the_audio_and_the_walk(self):
        self.assertEqual(self.walk(), 1, self.lines)
        got = self.got()
        self.assertEqual((got["walk audio"], got["walk audio why"], got["walk measure"]),
                         ("fail", "ale-rx exited 1", "pass"))
        self.assertEqual(self.results()["rows"]["radio_identify"]["status"], "fail")
        self.assert_no_frequency()
        self.assert_station_clean()


class RxWalkNoAudio(RxWalkBase):
    rx_env = {"FAKE_ARECORD_EXIT": "1"}

    def test_arecord_failing_fails_audio_and_measure(self):
        self.assertEqual(self.walk(), 1, self.lines)
        got = self.got()
        self.assertEqual((got["walk audio"], got["walk audio why"]), ("fail", "arecord exited 1"))
        self.assertEqual(got["walk measure"], "fail")
        self.assert_no_frequency()


class RxWalkSilence(RxWalkBase):
    """As found on the radio with its squelch closed: audio at about -61 dBFS. The walk fails, never passes on it."""
    rx_env = {"FAKE_ARECORD_AMP": "30"}  # a 30-count tone: about -64 dBFS RMS, under the floor

    def test_silent_audio_fails_audio_and_measure(self):
        self.assertEqual(self.walk(), 1, self.lines)
        got = self.got()
        self.assertEqual((got["walk audio"], got["walk measure"]), ("fail", "fail"))
        self.assertIn("effectively silent", got["walk audio why"])
        self.assertIn(f"floor of {radio_walk.AUDIO_FLOOR_DBFS:g} dBFS", got["walk audio why"])
        self.assertIn("effectively silent", got["walk measure why"])
        self.assertNotIn("walk audio words decoded", got, "silence is not decoded")
        self.assertEqual(self.results()["rows"]["radio_identify"]["status"], "fail")
        self.assert_no_frequency()
        self.assert_station_clean()


class RxWalkIdentifyFails(RxWalkBase):
    sim_kw = {"fault": "reject-identify"}

    def test_nothing_set_and_restore_not_run(self):
        self.assertEqual(self.walk(), 1, self.lines)
        got = self.got()
        self.assertEqual({s: got[f"walk {s}"] for s in radio_walk.RX_STEPS},
                         {"identify": "fail", "set": "not run", "audio": "not run", "measure": "not run",
                          "scan": "not run", "restore": "not run"})
        self.assertIn("G001", got["walk identify why"])
        self.assertEqual(got["walk restore why"], "not run: set-only, no saved dial")
        self.assertFalse(any(f.startswith(b"K0") for f in self.sim.frames), "nothing set")
        self.assertIn("identify fail, set not run", self.lines[-1])
        self.assert_no_frequency()
        self.assert_station_clean()


class RxWalkSetRejected(RxWalkBase):
    sim_kw = {"fault": "reject"}

    def test_g001_fails_the_set(self):
        self.assertEqual(self.walk(), 1, self.lines)
        got = self.got()
        self.assertEqual((got["walk identify"], got["walk set"], got["walk audio"]), ("pass", "fail", "not run"))
        self.assertIn("frequency 1", got["walk set why"])
        self.assertIn("G001", got["walk set why"])
        self.assert_no_frequency()
        self.assert_station_clean()


class RxWalkReadableRadio(RxWalkBase):
    """A station that does not transmit (ptt.method none) with a radio that reads back: the receive-only walk, with
    DIG set and read back and a real restore."""

    def make_sim(self):
        return SimCIV(addr=0x66, freq=SAVED)

    def setUp(self):
        super().setUp()
        p = tester_profile(self.radio.path, self.ptt)
        p["ptt"]["method"] = "none"
        del p["ptt"]["port"]
        sc.write_private(os.path.join(self.root, LABEL, "profile.json"), p)

    def test_read_back_and_the_dial_restored(self):
        self.assertEqual(self.walk(), 0, (self.lines, getattr(self.remote, "stderr", "")))
        got = self.got()
        self.assertEqual({s: got[f"walk {s}"] for s in radio_walk.RX_STEPS},
                         {"identify": "pass", "set": "pass", "audio": "pass", "measure": "pass", "scan": "not run",
                          "restore": "pass"})
        self.assertEqual((self.sim.freq, self.sim.mode), (SAVED, 0x01), "the saved dial is back")
        self.assertNotIn(0x1C, [f[4] for f in self.sim.frames if len(f) > 5 and f[2] == 0x66])
        self.assertEqual(self.keyed(), [], "the PTT port was never opened")
        self.assert_no_frequency()


ALE_SCAN = os.path.join(os.environ.get("GALE_TEST_BUILD") or os.path.join(REPO, "build"), "ale-scan")


class RouteBBase(RxWalkBase):
    """Route (b)'s scan step (issue #172) on SimPCR: station_char record walk --route b copies ale-scan, radio_cat.py
    and the station's plan made an audio receiver's beside the walk; the scan step runs ale-scan --source cat-audio
    on the pty radio and the fake arecord's stream. The data file is pcr2500.json with its CAT p95 and settle
    measured (a copy: the repo's is not measured yet)."""
    sim_kw = {"settle_s": 0.01}
    measured = True

    def setUp(self):
        super().setUp()
        radios = os.path.join(self.tmp.name, "radios")
        os.mkdir(radios)
        spec = json.loads(pathlib.Path(REPO, "plans", "radios", "pcr2500.json").read_text())
        if self.measured:
            spec["settle_s"].update(cat=0.05, after_set=0.02)
        pathlib.Path(radios, "pcr2500.json").write_text(json.dumps(spec))
        for k, v in (("RADIOS_DIR", radios), ("RX_WALK_SCAN_S", 5)):
            patcher = unittest.mock.patch.object(sc, k, v)
            patcher.start()
            self.addCleanup(patcher.stop)

    def walk(self, hz=(HZ1, HZ2), **kw):
        return super().walk(hz, route="b", ale_scan=ALE_SCAN, **kw)

    def scan_k0s(self):
        """The K0 frames after the walk's own: identify, two sets and four measure tunes."""
        return [f for f in self.pcr() if f.startswith(b"K0")][6:]


@unittest.skipUnless(os.path.isfile(ALE_SCAN), f"no {ALE_SCAN}: build it, or set GALE_TEST_BUILD")
class RxWalkRouteB(RouteBBase):
    def test_the_scan_step_runs_ale_scan_on_the_radio_and_passes_on_exit_0(self):
        rc = self.walk()
        self.assertEqual(rc, 0, (self.lines, getattr(self.remote, "stderr", "")))
        self.assertEqual((self.remote.job["route"], self.remote.job["scan_s"]), ("b", 5))
        got = self.got()
        self.assertEqual({s: got[f"walk {s}"] for s in radio_walk.RX_STEPS},
                         {"identify": "pass", "set": "pass", "audio": "pass", "measure": "pass", "scan": "pass",
                          "restore": "not run"})
        self.assertEqual(got["walk scan seconds"], "5")
        self.assertEqual(got["walk scan words decoded"], "0", "a tone has no word: counted, not required")
        visits = int(got["walk scan visits"])
        self.assertGreaterEqual(visits, 4, "Td 500 ms over 5 s")
        self.assertEqual(got["walk scan short visits"], "0")
        k0 = self.scan_k0s()
        self.assertEqual(len(k0), visits, "one K0 a visit")
        dials = {int(f[2:12]) for f in k0}
        self.assertGreater(len(dials), 1, "the station's plan, channel to channel")
        self.assertTrue(all(1_800_000 <= h <= 29_999_990 for h in dials))
        after = self.pcr()[self.pcr().index(k0[0]) - 5:self.pcr().index(k0[0])]
        self.assertEqual(after, [b"G300", b"H101", b"G300", b"G0?", b"J4100"],
                         "the helper identified the radio, squelch opened, before its first set")
        self.assertIn("(route b) on the station over ssh exited 0", self.lines[-1])
        self.assert_no_frequency()
        self.assert_station_clean()

    def test_the_station_gets_the_scanner_the_helper_and_the_audio_plan(self):
        sent = {}
        send = self.remote.send

        def spy(paths, remote, sub):
            sent[sub] = sorted(os.path.basename(p) for p in paths)
            return send(paths, remote, sub)
        self.remote.send = spy
        self.assertEqual(self.walk(), 0, self.lines)
        for f in ("ale-scan", "radio_cat.py", "walk-scan.plan", "radio_walk.py", "ale-rx"):
            self.assertIn(f, sent["tools"])
        self.assertEqual(sent["radios"], ["pcr2500.json"])
        self.assertEqual([n for n in os.listdir(os.path.join(self.root, LABEL)) if n.startswith("record-walk-")], [],
                         "the plan's local scratch is gone")

    def test_route_b_is_for_the_receive_only_walk(self):
        self.profile = tester_profile(self.radio.path, self.ptt)
        sc.write_private(os.path.join(self.root, LABEL, "profile.json"), self.profile)
        with unittest.mock.patch.object(sc, "RADIOS_DIR", os.path.join(REPO, "plans", "radios")):
            with self.assertRaisesRegex(sc.Refused, "--route is for the receive-only walk"):
                self.walk()
        self.assertEqual(self.remote.calls, [])

    def test_the_cli_takes_route_b_for_walk_only(self):
        out = []
        rc = sc.main(["--private-root", self.root, "record", LABEL, "pc", "--route", "b"], out=out.append)
        self.assertEqual(rc, 2)
        self.assertIn("--route are for record walk only", out[-1])


@unittest.skipUnless(os.path.isfile(ALE_SCAN), f"no {ALE_SCAN}: build it, or set GALE_TEST_BUILD")
class RxWalkRouteBNotMeasured(RouteBBase):
    """The data file's settle_s.cat and after_set as the repo has them (not measured): the walk's own measure step
    feeds the scan step, so the walk passes without a commit of the measured values."""
    measured = False

    def test_measure_feeds_scan_and_the_walk_passes(self):
        self.assertEqual(self.walk(), 0, (self.lines, getattr(self.remote, "stderr", "")))
        got = self.got()
        self.assertEqual((got["walk measure"], got["walk scan"]), ("pass", "pass"))
        self.assertEqual(got["walk scan timing from"], "the walk's measure")
        self.assertGreaterEqual(int(got["walk scan visits"]), 4)
        self.assertEqual(len(self.scan_k0s()), int(got["walk scan visits"]), "one K0 a visit")
        self.assert_no_frequency()
        self.assert_station_clean()


class RouteBScanArgs(unittest.TestCase):
    """radio_walk.scan_route_b's ale-scan argv: the measure step's values when it passed, else none (the data file's)."""
    JOB = {"cat_port": "/dev/serial/by-id/usb-X-if00-port0", "audio_device": DEVICE, "scan_s": 5, "route": "b"}

    def run_scan(self, measured, stderr=""):
        calls = []

        def fake_run(argv, **kw):
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 2 if stderr else 0, "", stderr)
        os.makedirs(SCRATCH, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=SCRATCH) as d, \
                unittest.mock.patch.object(radio_walk.subprocess, "run", fake_run):
            st = radio_walk.scan_route_b({"model": "x"}, dict(self.JOB, measured=measured), d)
        return calls[0], st

    def test_measured_values_go_to_ale_scan(self):
        m = radio_walk.measured_ms(radio_walk.step("pass", "", [("CAT p95 ms", 41), ("audio settle p95 ms", 30)]))
        self.assertEqual(m, {"cat_p95_ms": 41, "settle_ms": 30})
        argv, st = self.run_scan(m)
        self.assertEqual(argv[argv.index("--cat-p95-ms") + 1], "41")
        self.assertEqual(argv[argv.index("--settle-ms") + 1], "30")
        self.assertIn(["timing from", "the walk's measure"], st["values"])

    def test_a_failed_measure_leaves_the_data_file_s_values(self):
        self.assertIsNone(radio_walk.measured_ms(radio_walk.step("fail", "no audio", [("tunes", 3)])))
        argv, st = self.run_scan(None, "ale-scan: cat-audio: refused: not measured: run the walk (the data file's "
                                       "settle_s.cat is null)\n")
        self.assertNotIn("--cat-p95-ms", argv)
        self.assertNotIn("--settle-ms", argv)
        self.assertEqual(st["status"], "fail")
        self.assertIn("not measured: run the walk", st["why"])
        self.assertIn(["timing from", "the data file"], st["values"])


class RxStationSide(unittest.TestCase):
    """tools/radio_walk.py's receive-only path in process."""

    JOB = {"receive_only": True, "cat_port": "/dev/serial/by-id/usb-SECRET-if00-port0", "audio_device": DEVICE,
           "hz": [HZ1, HZ2], "audio_s": 1, "tunes": 2, "dwell_s": 0.2}
    PCR = os.path.join(REPO, "plans", "radios", "pcr2500.json")

    def test_maximum_receive_job_keeps_full_timeouts(self):
        import numpy as np
        import scipy.signal  # load before mocking subprocess.run
        job = dict(self.JOB, audio_s=60, route="b", scan_s=600)
        with unittest.mock.patch.object(radio_walk.os.path, "isfile", return_value=True), \
                unittest.mock.patch("gale_rx.check_row_cat_port"), \
                unittest.mock.patch.object(radio_walk.shutil, "which", return_value="/usr/bin/arecord"), \
                unittest.mock.patch.object(radio_walk.os, "access", return_value=True):
            spec = radio_walk.rx_preflight(job, self.PCR, False)
        os.makedirs(SCRATCH, exist_ok=True)
        recording = (radio_walk.CAPTURE_RATE, np.full(480, 1000, dtype=np.int16))
        with tempfile.TemporaryDirectory(dir=SCRATCH) as d, \
                unittest.mock.patch("scipy.io.wavfile.read", return_value=recording), \
                unittest.mock.patch.object(radio_walk.subprocess, "run") as run:
            run.return_value = subprocess.CompletedProcess([], 0, "", "")
            radio_walk.audio(job, d)
            radio_walk.scan_route_b(spec, job, d)
        self.assertEqual([call.kwargs["timeout"] for call in run.call_args_list],
                         [job["audio_s"] + 30, job["audio_s"] * 10 + 60, job["scan_s"] + 90])

    def test_stuck_recorder_fails_measure_after_kill(self):
        with unittest.mock.patch.object(radio_walk.subprocess, "Popen") as start, \
                unittest.mock.patch.object(radio_walk.threading, "Thread") as reader, \
                unittest.mock.patch.object(radio_walk.time, "sleep") as sleep:
            proc = start.return_value
            proc.poll.return_value = None
            proc.wait.side_effect = subprocess.TimeoutExpired("arecord", 5)
            result = radio_walk.measure(None, self.JOB, lambda hz: 0.01)
        proc.terminate.assert_called_once_with()
        proc.kill.assert_called_once_with()
        self.assertEqual(proc.wait.call_args_list, [unittest.mock.call(5)] * 2)
        reader.return_value.join.assert_called_once_with(5)
        self.assertEqual(sleep.call_args_list, [unittest.mock.call(0.2)] * 3 + [unittest.mock.call(0.5)])
        self.assertEqual(result["status"], "fail")
        self.assertIn("after kill", result["why"])

    def test_the_steps_match_station_char(self):
        self.assertEqual(radio_walk.RX_STEPS, sc.RX_WALK_STEPS)
        self.assertEqual(radio_walk.RX_JOB_KEYS, {"receive_only", "cat_port", "audio_device", "hz", "audio_s", "tunes",
                                                  "dwell_s"})

    def test_no_ale_rx_is_exit_2_one_line_and_nothing_opened(self):
        out = io.StringIO()
        with unittest.mock.patch.object(radio_walk.shutil, "which", return_value="/usr/bin/arecord"):
            rc = radio_walk.main(["--data-file", self.PCR], stdin=io.StringIO(json.dumps(self.JOB)), out=out)
        self.assertEqual(rc, 2)
        line = out.getvalue()
        self.assertEqual(len(line.splitlines()), 1)
        doc = json.loads(line)
        self.assertEqual((doc["exit"], doc["receive_only"]), (2, True))
        self.assertIn("ale-rx is not beside the walk", doc["refused"])
        self.assertTrue(all(doc["steps"][s]["status"] == "not run" for s in radio_walk.RX_STEPS))
        for v in ("SECRET", str(HZ1), str(HZ2)):
            self.assertNotIn(v, line)

    def test_the_keyed_walk_refuses_a_set_only_file(self):
        import gale_key
        job = {k: None for k in radio_walk.JOB_KEYS}
        job.update(hz=[HZ1, HZ2])
        with unittest.mock.patch.object(gale_key, "player_path", return_value="/usr/bin/aplay"):
            code, steps, refused = radio_walk.walk(job, self.PCR, opener=lambda s, p: self.fail("opened"))
        self.assertEqual(code, 2)
        self.assertIn("set-only", refused)

    def in_process(self, scan):
        import radio_drivers
        from radio_sims import SimPort
        spec = radio_drivers.parse_radio_file(pathlib.Path(self.PCR).read_bytes(), "pcr2500.json")
        sim = SimPCR()
        ok = radio_walk.step("pass", "stubbed")
        real_mkdtemp = tempfile.mkdtemp
        os.makedirs(SCRATCH, exist_ok=True)
        with unittest.mock.patch.object(radio_walk, "rx_preflight", return_value=spec), \
                unittest.mock.patch.object(radio_walk, "audio", return_value=ok), \
                unittest.mock.patch.object(radio_walk, "measure", return_value=ok), \
                unittest.mock.patch.object(radio_walk, "scan_step", scan), \
                unittest.mock.patch.object(radio_walk.tempfile, "mkdtemp",
                                           side_effect=lambda **kw: real_mkdtemp(dir=SCRATCH)):
            def opener(s, p):
                d = radio_drivers.open_driver(s, port=SimPort(sim))
                d._idle_until = 0.0
                return d
            return radio_walk.rx_walk(dict(self.JOB), self.PCR, opener=opener)

    def test_the_settle_time_and_the_percentiles(self):
        import numpy as np
        rate = radio_walk.CAPTURE_RATE
        t = np.arange(rate) / rate
        x = 3000 * np.sin(2 * np.pi * 1000 * t)
        x[:int(0.05 * rate)] *= 0.01  # 50 ms quiet after the set, then the steady audio
        self.assertAlmostEqual(radio_walk.settle_s(x, 100.0, 100.0, 1.0), 0.05, places=2)
        self.assertEqual(radio_walk.settle_s(x[int(0.05 * rate):], 100.0, 100.0, 0.9), 0.0)
        self.assertIsNone(radio_walk.settle_s(x, 100.0, 100.5, 1.0), "the stream does not cover the dwell")
        self.assertEqual(radio_walk.percentiles_ms([0.01 * i for i in range(1, 21)]),
                         [("p50 ms", 100), ("p95 ms", 190), ("max ms", 200)])

    def test_the_silence_floor(self):
        import numpy as np
        t = np.arange(radio_walk.CAPTURE_RATE) / radio_walk.CAPTURE_RATE
        for amp, quiet in ((102, True), (1500, False)):  # 102: the closed squelch's peak as found
            why, values = radio_walk.silent(amp * np.sin(2 * np.pi * 1000 * t))
            self.assertEqual(why is not None, quiet, (amp, values))
        self.assertIsNotNone(radio_walk.silent(np.zeros(100))[0])
        self.assertEqual(radio_walk.silent(np.zeros(0))[1][0], ("level dBFS", "-inf"))
        self.assertLess(radio_walk.AUDIO_FLOOR_DBFS, -28.0, "under the open squelch's band noise as found")
        self.assertGreater(radio_walk.AUDIO_FLOOR_DBFS, -61.0, "over the closed squelch's silence as found")

    def test_a_disturbed_dwell_is_left_out(self):
        """Band noise with a fade or a burst in a dwell's second half: the dwell is disturbed, left out of the settle
        figures and counted; too few clean dwells fail."""
        import numpy as np
        rate, rnd = radio_walk.CAPTURE_RATE, np.random.default_rng(172)
        noise = lambda: 3000 * rnd.standard_normal(rate)  # noqa: E731  one second of steady noise
        clean = noise()
        clean[:int(0.03 * rate)] *= 0.01  # 30 ms muted after the set, then the band
        burst = noise()
        burst[int(0.7 * rate):int(0.8 * rate)] *= 4  # a signal comes and goes after the radio settled
        fade = noise()
        fade[int(0.9 * rate):] *= 0.2  # the band fades at the dwell's end
        self.assertEqual(radio_walk.dwell_settle(clean, 0.0, 0.0, 1.0), (0.03, False))
        for x in (burst, fade):
            settle, disturbed = radio_walk.dwell_settle(x, 0.0, 0.0, 1.0)
            self.assertTrue(disturbed)
            self.assertGreater(settle, 0.5, "the old figure: the fade or burst, not the radio")
        self.assertIsNone(radio_walk.dwell_settle(clean, 0.0, 0.5, 1.0))
        dwells = [(0.03, False)] * 3 + [(0.85, True), (0.96, True)]
        why, values = radio_walk.settle_stats(dwells)
        self.assertIsNone(why)
        self.assertEqual(dict(values), {"audio settle p50 ms": 30, "audio settle p95 ms": 30, "audio settle max ms": 30,
                                        "audio settle tunes": 3, "audio settle disturbed left out": 2})
        why, values = radio_walk.settle_stats([(0.03, False)] * 2 + [(0.9, True)] * 3)
        self.assertIn("too few clean dwells for the settle time: 2 of 5, 3 needed", why)
        self.assertEqual(dict(values)["audio settle disturbed left out"], 3)
        self.assertIn("too few clean dwells", radio_walk.settle_stats([(0.03, False), (0.9, True)])[0], "2 at least")

    def test_the_scan_hook(self):
        self.assertEqual(radio_walk.scan_step(None, None, {}, None)["status"], "not run")
        code, steps, _ = self.in_process(lambda drv, spec, job, scratch: radio_walk.step("pass", "", [("words", 3)]))
        self.assertEqual((code, steps["scan"]["status"], steps["scan"]["values"]), (0, "pass", [["words", "3"]]))
        code, steps, _ = self.in_process(lambda drv, spec, job, scratch: radio_walk.step("fail", "no scan"))
        self.assertEqual((code, steps["scan"]["status"]), (1, "fail"))

        def boom(*a):
            raise RuntimeError("route defect")
        code, steps, _ = self.in_process(boom)
        self.assertEqual((code, steps["scan"]["status"], steps["restore"]["why"]),
                         (1, "fail", "not run: set-only, no saved dial"))


if __name__ == "__main__":
    unittest.main()
