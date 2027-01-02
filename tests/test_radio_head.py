#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for tools/radio_head.py and gale-rx driving a radio head, the 857Draws unit
(docs/station-controller.md, "A radio head: the 857Draws unit").

  PYTHONDONTWRITEBYTECODE=1 python3 -I tests/test_radio_head.py

No Pi, no ssh and no radio are reached. ssh is a fake that plays draws-setfreq on the Pi as its
README gives it (the dial on standard input, one JSON line, exit codes 0 to 8); draws-send is a
fake that records the WAV it was given and exits as told. The controller runs under gale-rx's
--test-fakes, with the fakes of tests/test_gale_rx.py for everything else (arecord, scp, the core's
SIS client and its control group). The frequencies are made-up test values.
"""
import hashlib
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock
import wave

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from station_fixture import example_tree  # noqa: E402
EXAMPLE = example_tree()
REPO = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(REPO, "tools"))
sys.path.insert(0, HERE)

import gale_rx  # noqa: E402
import radio_head  # noqa: E402
import radio_mode  # noqa: E402
import sis  # noqa: E402
import test_gale_rx as T  # noqa: E402

DIAL = T.NET_HZ  # a made-up test dial, on a 10 Hz step
UNIT = "draws857"

# ssh as the controller runs it for draws-setfreq: "-T -o ... HOST REMOTE", the dial on stdin. It
# plays draws-setfreq (stations/draws-pi/bin/draws-setfreq): FAKE_UNIT_PLAN, one word per call,
# the last repeated: ok, off (exit 8), rb (read back 10 Hz off, exit 4), mode (USB, exit 5),
# ptt (exit 7), hang (never answers), ssh (exit 255). While the file FAKE_UNIT_OFF_FILE exists,
# every call is off.
FAKE_SSH = r'''#!/usr/bin/env python3
import json, os, sys, time
a = sys.argv[1:]
if "-O" in a:
    # ssh -O check on the held-open master's socket (radio_head.HOLD_CHECK_SCRIPT): FAKE_HOLD_MASTER=1
    # says a master runs (exit 0), else none does (exit 255).
    with open(os.environ.get("FAKE_HOLD_LOG", os.devnull), "a") as f:
        f.write(json.dumps({"argv": a}) + "\n")
    sys.exit(0 if os.environ.get("FAKE_HOLD_MASTER") == "1" else 255)
if a and a[-1].startswith("# gale-rx gate: "):
    # The unit's gate (radio_head.GATE_SCRIPTS): the real script, run here by sh against a fake Pi,
    # its station.env and tx-enabled file under the test's directory, with a sudo shim. FAKE_GATE_FAIL
    # is an exit code to give instead (255: ssh failed).
    op = a[-1].split("\n", 1)[0].split(": ", 1)[1]
    with open(os.environ["FAKE_GATE_LOG"], "a") as f:
        f.write(json.dumps({"op": op, "argv": a[:-1]}) + "\n")
    if os.environ.get("FAKE_GATE_FAIL"):
        sys.exit(int(os.environ["FAKE_GATE_FAIL"]))
    script = a[-1].replace("/etc/draws-station/station.env", os.environ["FAKE_PI_ENV"])
    os.execvpe("sh", ["sh", "-c", script], dict(os.environ, PATH=os.environ["FAKE_PI_BIN"] + ":" + os.environ["PATH"]))
if a and a[-1].startswith("# gale-rx watch"):
    sys.exit(1)  # no watch on this fake Pi
if a and a[-1].startswith("# gale-rx cut"):
    # A cut order that finds no send program: the Pi shows nothing about the frame, so there is no proof.
    print("CUT at 2026-01-01T00:00:00.000Z\nCUT found 0\nCUT gone yes\nCUT lock free\n"
          "CUT pin 26: op dl pd | lo\nCUT end")
    sys.exit(0)
hz = sys.stdin.readline().strip()
logp = os.environ["FAKE_UNIT_LOG"]
n = sum(1 for _ in open(logp)) if os.path.exists(logp) else 0
plan = os.environ.get("FAKE_UNIT_PLAN", "ok").split(",")
mode = plan[n] if n < len(plan) else plan[-1]
if os.path.exists(os.environ.get("FAKE_UNIT_OFF_FILE", "/nonexistent")):
    mode = "off"
with open(logp, "a") as f:
    f.write(json.dumps({"argv": a, "stdin_hz": hz, "plan": mode}) + "\n")
if mode == "hang":
    time.sleep(60)
if mode == "ssh":
    sys.exit(255)
if mode == "off":
    sys.stderr.write("draws-setfreq: that frequency is not on the authorised channel list\n")
    sys.exit(8)
if mode == "ptt":
    sys.exit(7)
h = int(hz)
rec = {"event": "freq", "set_hz": h, "read_hz": h + (10 if mode == "rb" else 0),
       "mode": "USB" if mode == "mode" else "PKTUSB"}
rec["ok"] = mode == "ok"
print(json.dumps(rec, separators=(",", ":")))
sys.stderr.write(f"draws-setfreq: asked for {h} Hz\n")
sys.exit({"ok": 0, "rb": 4, "mode": 5}[mode])
'''

# sudo on the fake Pi: -n dropped and the command run as the test's user, except that stat reports
# the owner as root (uid FAKE_PI_UID, default 0), since a test cannot make a file root's.
FAKE_SUDO = r'''#!/bin/sh
[ "$1" = -n ] && shift
if [ "$1" = stat ]; then
    echo "${FAKE_PI_UID:-0} $(stat -c %a -- "$5")"
    exit 0
fi
exec "$@"
'''

# draws-send as the controller runs it: "draws-send [--ale-answer] WAV". It records the WAV's sha256 and whether
# DRAWS_DRY_RUN is set, and exits FAKE_SEND_EXIT (default 0); in a dry run it prints draws-send's
# dry lines. FAKE_SEND_SLEEP holds it that long first (the Pi playing the burst).
FAKE_SEND = r'''#!/usr/bin/env python3
import hashlib, json, os, sys, time
wav = sys.argv[-1]
data = open(wav, "rb").read()
sha = hashlib.sha256(data).hexdigest()
with open(os.environ["FAKE_SEND_LOG"], "a") as f:
    f.write(json.dumps({"argv": sys.argv[1:], "sha256": sha, "dry": os.environ.get("DRAWS_DRY_RUN"),
                        "env": os.environ.get("DRAWS_UPSTREAM_ENV"), "ssh": os.environ.get("DRAWS_SSH"),
                        "control": os.environ.get("DRAWS_SSH_CONTROL"), "go": os.environ.get("DRAWS_SEND_GO"),
                        "go_wait": os.environ.get("DRAWS_SEND_GO_WAIT")}) + "\n")
time.sleep(float(os.environ.get("FAKE_SEND_SLEEP", "0")))
if os.environ.get("FAKE_SEND_COPY"):
    open(os.path.join(os.environ["FAKE_SEND_COPY"], sha + ".wav"), "wb").write(data)
if os.environ.get("DRAWS_DRY_RUN") == "1":
    print("DRY: ssh -T test@pi 'cd /var/spool/draws-station/tx && cat > .x.part' < " + wav)
    print(f"DRY: compare the Pi's SHA-256 with {sha}; on a mismatch: ssh -T test@pi 'rm'")
    print("DRY: ssh -T test@pi 'draws-txwav x'")
    sys.exit(0)
code = int(os.environ.get("FAKE_SEND_EXIT", "0"))
if code == 0:
    print("draws-ptt: on")  # a line of the Pi's that is not the tx line
    print('{"event":"tx","port":"left","file":"x.wav","audio_s":1.000000,'
          '"ptt_on":"2026-12-01T01:00:00.100Z","play_start":"2026-12-01T01:00:00.205Z",'
          '"ptt_off":"2026-12-01T01:00:01.350Z","player":"held"}')
sys.exit(code)
'''

# gale-tx writing a real WAV, 8 kHz mono, one second per FAKE_TX_SECONDS (default 1).
FAKE_GALE_TX_WAV = r'''import os, sys, wave
a = sys.argv[1:]
out, inp = a[a.index("--out") + 1], a[a.index("--in") + 1]
data = open(inp, "rb").read()
n = int(8000 * float(os.environ.get("FAKE_TX_SECONDS", "1")))
with wave.open(out, "wb") as w:
    w.setnchannels(1); w.setsampwidth(2); w.setframerate(8000)
    w.writeframes((data * (2 * n // max(1, len(data)) + 1))[:2 * n])
'''

UNIT_TABLE = {
    "version": 1,
    "radios": [{"radio": UNIT, "hfPortDescr": "the 857Draws unit (test)", "hfChannelType": "simplex",
                "transmit": True, "receive": True, "freq_range_hz": [1800000, 29999990], "modes": ["DIG"],
                "driver": "draws-unit", "ptt": "draws-send", "driver_file": None, "radioActiveAntenna": 1,
                "radioScanSet": None}],
    "antennaTable": [{"antennaIndex": 1, "antennaModel": "the unit's antenna port", "antennaMode": "RxTx"}],
    "patchConnectionsTable": [{"patchPortA": "draws857:rx-audio", "patchPortB": "har:Draws857",
                               "patchConnectionStatus": "seized"}],
}


def write(path, text, mode=0o600):
    T.write(path, text, mode)


class Fakes:
    """The fake ssh, draws-send and the unit's settings file in directory d."""

    def __init__(self, d):
        self.d = d
        self.ssh = os.path.join(d, "fake-ssh")
        self.send = os.path.join(d, "fake-draws-send")
        self.envfile = os.path.join(d, "upstream.env")
        self.unit_log = os.path.join(d, "unit.jsonl")
        self.send_log = os.path.join(d, "send.jsonl")
        write(self.ssh, FAKE_SSH, 0o755)
        write(self.send, FAKE_SEND, 0o755)
        write(self.envfile, 'DRAWS_PI_HOST=test@pi\nDRAWS_PI_SSH_OPTS="-o HostKeyAlias=test"\n', 0o644)
        # The fake Pi: its station.env, its tx-enabled file's directory and its sudo.
        self.pi = os.path.join(d, "pi")
        self.pi_bin = os.path.join(self.pi, "bin")
        self.pi_env = os.path.join(self.pi, "station.env")
        self.tx_file = os.path.join(self.pi, "etc", "tx-enabled")
        self.gate_log = os.path.join(d, "gate.jsonl")
        os.makedirs(os.path.dirname(self.tx_file))
        write(os.path.join(self.pi_bin, "sudo"), FAKE_SUDO, 0o755)
        write(self.pi_env, f"TX_ENABLE_FILE={self.tx_file}\n", 0o644)

    def env(self):
        """The fakes' environment for the gate."""
        return {"FAKE_GATE_LOG": self.gate_log, "FAKE_PI_ENV": self.pi_env, "FAKE_PI_BIN": self.pi_bin}

    def put_gate(self, text, mode=0o644):
        """A tx-enabled file on the fake Pi, as if written there."""
        write(self.tx_file, text, mode)

    def gate_ops(self):
        return [c["op"] for c in self.calls(self.gate_log)]

    def calls(self, path):
        if not os.path.exists(path):
            return []
        return [json.loads(x) for x in pathlib.Path(path).read_text().splitlines() if x.strip()]


class Driver(unittest.TestCase):
    """radio_head.DrawsUnit against the fakes."""

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="radio-head-test-")
        self.f = Fakes(self.d)
        self.saved = {k: os.environ.get(k) for k in ("FAKE_UNIT_LOG", "FAKE_UNIT_PLAN", "FAKE_SEND_LOG", "FAKE_SEND_EXIT",
                                                     "FAKE_GATE_FAIL", "FAKE_PI_UID", *self.f.env())}
        os.environ.update(FAKE_UNIT_LOG=self.f.unit_log, FAKE_SEND_LOG=self.f.send_log, **self.f.env())
        self.unit = radio_head.DrawsUnit(self.f.envfile, send_bin=self.f.send, env={"DRAWS_SSH": self.f.ssh})

    def tearDown(self):
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.d, ignore_errors=True)

    def plan(self, p):
        os.environ["FAKE_UNIT_PLAN"] = p

    def assert_no_dial(self, text):
        for pat in T.freq_patterns(DIAL):
            self.assertNotIn(pat, text)

    def test_audio_inventory_asks_only_for_the_read_only_pi_helper(self):
        reply = subprocess.CompletedProcess([], 0, '{"audio":[{"card":"Fixture","device":1,"capture":true,"playback":false}]}', "")
        with unittest.mock.patch.object(radio_head.subprocess, "run", return_value=reply) as run:
            self.assertEqual(self.unit.audio_inventory(), [
                {"card": "Fixture", "device": 1, "capture": True, "playback": False},
            ])
        self.assertEqual(run.call_args.args[0][-1],
                         "exec /usr/bin/python3 -I /usr/local/lib/greybeard-ale/alsa_inventory.py")
        self.assertEqual(run.call_args.kwargs["stdin"], subprocess.DEVNULL)
        self.assertEqual(self.unit.orders, 0)

    def test_tune_sets_and_reads_back_with_the_dial_off_the_command_line(self):
        self.plan("ok")
        self.assertEqual(self.unit.tune(DIAL, "DIG"), (DIAL, "DIG"), "PKTUSB is DIG with DIG MODE USER-U")
        self.assertEqual(self.unit.read(), (DIAL, "DIG"))
        call = self.f.calls(self.f.unit_log)[0]
        self.assertEqual(call["stdin_hz"], str(DIAL), "the dial goes on ssh's standard input")
        self.assert_no_dial(" ".join(call["argv"]))
        self.assertEqual(call["argv"][-2], "test@pi")
        self.assertIn("-o", call["argv"])
        self.assertIn("HostKeyAlias=test", call["argv"], "the unit's own ssh options")
        self.assertIn("BatchMode=yes", call["argv"])
        self.assertEqual(call["argv"][-1], 'read -r hz && exec /usr/local/bin/draws-setfreq "$hz" DIG',
                         "the dial and the mode DIG, set by CAT on the Pi")

    def test_off_the_authorised_list_is_a_refusal_naming_no_dial(self):
        self.plan("off")
        with self.assertRaises(radio_head.Refused) as e:
            self.unit.tune(DIAL, "DIG")
        self.assertIn("exit 8", str(e.exception))
        self.assert_no_dial(str(e.exception))
        with self.assertRaises(radio_head.CatError):
            self.unit.read()

    def test_a_read_back_that_differs_is_returned_for_the_caller_to_compare(self):
        self.plan("rb")
        self.assertEqual(self.unit.tune(DIAL, "DIG"), (DIAL + 10, "DIG"))
        self.plan("mode")
        self.assertEqual(self.unit.tune(DIAL, "DIG")[1], "USB")
        with self.assertRaises(radio_head.CatError):
            self.unit.read()  # nothing read back as set is kept

    def test_ptt_high_ssh_failure_and_no_answer_are_cat_errors(self):
        for p in ("ptt", "ssh"):
            self.plan(p)
            with self.assertRaises(radio_head.CatError) as e:
                self.unit.tune(DIAL, "DIG")
            self.assert_no_dial(str(e.exception))
        self.plan("hang")
        u = radio_head.DrawsUnit(self.f.envfile, env={"DRAWS_SSH": self.f.ssh}, setfreq_timeout_s=1.0)
        t0 = time.monotonic()
        with self.assertRaises(radio_head.CatError):
            u.tune(DIAL, "DIG")
        self.assertLess(time.monotonic() - t0, 5)

    def test_settable_refuses_before_any_order(self):
        for hz, mode in ((DIAL + 5, "DIG"), (DIAL, "USB"), (31_000_000, "DIG"), (1_000_000, "DIG")):
            with self.assertRaises(radio_head.Refused):
                self.unit.tune(hz, mode)
        self.assertEqual(self.f.calls(self.f.unit_log), [])

    def wav(self):
        p = os.path.join(self.d, "b.wav")
        pathlib.Path(p).write_bytes(b"RIFF burst")
        return p

    def test_send_outcomes_by_exit_code(self):
        wav = self.wav()
        for code, keyed in ((0, True), (3, False), (10, False), (2, False), (11, None), (1, None), (130, None)):
            os.environ["FAKE_SEND_EXIT"] = str(code)
            out = self.unit.send(wav, 10)
            self.assertIs(out.keyed, keyed, code)
            self.assertEqual(out.code, code)
            if keyed is None:
                self.assertIn("may have gone out", out.why)
        sent = self.f.calls(self.f.send_log)[0]
        self.assertEqual(sent["argv"], [wav])
        self.assertEqual(sent["env"], self.f.envfile, "draws-send reads the same settings file")
        self.assertIsNone(sent["dry"])

    def test_a_send_carries_its_times_and_the_pi_s_tx_line(self):
        os.environ["FAKE_SEND_EXIT"] = "0"
        before = time.time()
        out = self.unit.send(self.wav(), 10)
        self.assertTrue(before <= out.started <= out.ended <= time.time())
        self.assertEqual(out.tx, {"ptt_order": None, "ptt_on": "2026-12-01T01:00:00.100Z",
                                  "play_start": "2026-12-01T01:00:00.205Z", "ptt_off": "2026-12-01T01:00:01.350Z",
                                  "audio_s": 1.0, "lead_ms": None, "player": "held"})
        os.environ["FAKE_SEND_EXIT"] = "3"
        out = self.unit.send(self.wav(), 10)
        self.assertIsNone(out.tx, "no tx line: nothing was keyed")
        self.assertIsNotNone(out.started)

    def test_an_ale_answer_frame_is_sent_with_ale_answer_and_no_other_send_is(self):
        """Alex, 2026-12-01: the Pi's second DUMMY LOAD attestation check is dropped for ALE answer frames only."""
        os.environ["FAKE_SEND_EXIT"] = "0"
        wav = self.wav()
        self.unit.send(wav, 10)
        self.unit.send(wav, 10, ale_answer=True)
        self.unit.send(wav, 10, dry=True, ale_answer=True)
        self.assertEqual([c["argv"] for c in self.f.calls(self.f.send_log)],
                         [[wav], ["--ale-answer", wav], ["--ale-answer", wav]])

    def test_the_stand_s_draws_send_records_which_file_the_one_use_name_points_at(self):
        """T1's stand counts a radio head's ALE frames by this (tools/agent_walk.py ale_frames): the order's own name,
        tx-<token>.wav, says nothing of what the frame is."""
        import rt_stand
        write(self.f.send, rt_stand.FAKE_DRAWS_SEND, 0o755)
        wav = os.path.join(self.d, "ale-77-1.wav")
        with wave.open(wav, "wb") as w:
            w.setnchannels(1), w.setsampwidth(2), w.setframerate(8000)
            w.writeframes(b"\0\0" * 80)
        log, spool = os.path.join(self.d, "aplay.jsonl"), os.path.join(self.d, "air")
        os.mkdir(spool)
        frame = radio_head.Frame(self.unit)
        with unittest.mock.patch.dict(os.environ, {"FAKE_APLAY_LOG": log, "RT_AIR_SPOOL": spool,
                                                   "RT_PI_DIAL": os.path.join(self.d, "no-dial")}):
            out = self.unit.send(wav, 10, ale_answer=True, frame=frame)
        frame.over.set(), frame.wake.set()
        self.assertEqual(out.code, 0, out.why)
        start = self.f.calls(log)[0]
        self.assertEqual(os.path.basename(start["args"][-1]), f"tx-{frame.token}.wav")
        self.assertEqual(start["of"], "ale-77-1.wav")

    def test_a_5066_frame_names_its_go_file_and_no_go_is_not_keyed(self):
        """Issue #95: with go, draws-send has the Pi ask go? just before PTT on (DRAWS_SEND_GO); its exit 4, no go,
        keyed nothing. Without go, no DRAWS_SEND_GO reaches draws-send, even one in this process's environment."""
        wav = self.wav()
        os.environ["FAKE_SEND_EXIT"] = "4"
        os.environ["DRAWS_SEND_GO"] = "/stale"
        self.addCleanup(os.environ.pop, "DRAWS_SEND_GO", None)
        out = self.unit.send(wav, 10, ale_answer=True, go=wav + ".go")
        self.assertIs(out.keyed, False)
        self.assertIn("no go before PTT on", out.why)
        self.unit.send(wav, 10)
        self.assertEqual([c["go"] for c in self.f.calls(self.f.send_log)], [wav + ".go", None])
        got = radio_head.parse_tx('{"event":"tx","audio_s":1,"go_at":"2026-12-01T01:00:00.090Z",'
                                  '"ptt_on":"2026-12-01T01:00:00.100Z"}')
        self.assertEqual(got["go_at"], "2026-12-01T01:00:00.090Z")
        self.assertNotIn("go_at", radio_head.parse_tx('{"event":"tx","audio_s":1}'), "only when the Pi asked")

    def test_a_prepared_rlsu_reply_asks_for_the_timed_go_and_nothing_else_does(self):
        """A radio head's prepared RLSU reply: go_wait with go sets DRAWS_SEND_GO_WAIT=1 (draws-send holds go? until
        the file says go). Without it none reaches draws-send, even one in this process's environment."""
        wav = self.wav()
        os.environ["DRAWS_SEND_GO_WAIT"] = "1"
        self.addCleanup(os.environ.pop, "DRAWS_SEND_GO_WAIT", None)
        self.unit.send(wav, 10, ale_answer=True, go=wav + ".go", go_wait=True)
        self.unit.send(wav, 10, ale_answer=True, go=wav + ".go")
        self.unit.send(wav, 10, go_wait=True)
        self.assertEqual([(c["go"], c["go_wait"]) for c in self.f.calls(self.f.send_log)],
                         [(wav + ".go", "1"), (wav + ".go", None), (None, None)])

    def test_parse_tx_keeps_only_the_times_and_the_length_in_their_form(self):
        line = ('{"event":"tx","port":"left","file":"send-x.wav","audio_s":1.568,'
                '"ptt_on":"2026-12-01T01:00:00.100Z","ptt_off":"2026-12-01T01:00:01.950Z"}')
        # a draws-txwav before the play stamp: no play_start, no player
        self.assertEqual(radio_head.parse_tx("noise\n" + line + "\n"),
                         {"ptt_order": None, "ptt_on": "2026-12-01T01:00:00.100Z", "play_start": None,
                          "ptt_off": "2026-12-01T01:00:01.950Z", "audio_s": 1.568, "lead_ms": None, "player": None})
        # the PTT lead's stamps (docs/test-procedure.md, "The PTT lead"): ptt_order before PTT is asked on, ptt_on
        # once it is on, and the lead set
        led = radio_head.parse_tx(line[:-1] + ',"ptt_order":"2026-12-01T01:00:00.086Z","lead_ms":100}')
        self.assertEqual((led["ptt_order"], led["ptt_on"], led["lead_ms"]),
                         ("2026-12-01T01:00:00.086Z", "2026-12-01T01:00:00.100Z", 100))
        for lead in ('"100"', "true", "-1", "1001", "100.5"):
            self.assertIsNone(radio_head.parse_tx(line[:-1] + f',"lead_ms":{lead}}}')["lead_ms"], lead)
        for player, play, want in (("held", '"2026-12-01T01:00:00.212Z"', "2026-12-01T01:00:00.212Z"),
                                   ("aplay", '"2026-12-01T01:00:00.199Z"', "2026-12-01T01:00:00.199Z"),
                                   ("vlc", "null", None)):
            got = radio_head.parse_tx(line[:-1] + f',"play_start":{play},"player":"{player}"}}')
            self.assertEqual((got["play_start"], got["player"]), (want, player if player != "vlc" else None), player)
        self.assertIsNone(radio_head.parse_tx(""))
        self.assertIsNone(radio_head.parse_tx('{"event":"freq","ptt_on":"2026-12-01T01:00:00.100Z"}\nnot json'))
        bad = radio_head.parse_tx('{"event":"tx","audio_s":true,"ptt_on":"2026-12-01 01:00:00","ptt_off":7}')
        self.assertEqual(bad, {"ptt_order": None, "ptt_on": None, "play_start": None, "ptt_off": None, "audio_s": None,
                               "lead_ms": None, "player": None})
        self.assertEqual(radio_head.parse_tx('{"event":"tx","audio_s":"2.5"}')["audio_s"], 2.5)
        two = radio_head.parse_tx('{"event":"tx","audio_s":1}\n{"event":"tx","audio_s":2}')
        self.assertEqual(two["audio_s"], 2.0, "the last tx line")

    def test_dry_run_sends_nothing_and_says_so(self):
        wav = self.wav()
        os.environ["FAKE_SEND_EXIT"] = "0"
        out = self.unit.send(wav, 10, dry=True)
        self.assertIs(out.keyed, False)
        self.assertTrue(out.dry)
        self.assertEqual(out.dry_sha, hashlib.sha256(b"RIFF burst").hexdigest())
        self.assertEqual(self.f.calls(self.f.send_log)[0]["dry"], "1")

    def test_no_answer_from_draws_send_may_have_gone_out(self):
        os.environ["FAKE_SEND_EXIT"] = "0"
        os.environ["FAKE_SEND_SLEEP"] = "5"
        try:
            out = self.unit.send(self.wav(), 1)
        finally:
            os.environ.pop("FAKE_SEND_SLEEP")
        self.assertIsNone(out.keyed)


    # -- the gate: the Pi's tx-enabled file (docs/station-controller.md, "The dummy-load interlock")
    def test_gate_write_read_and_remove_run_the_real_scripts(self):
        g = self.unit.gate("read")
        self.assertEqual(g.kind, "absent")
        text = "marker = DUMMY_LOAD_CONFIRMED\nradio = draws857\n"
        g = self.unit.gate("write", text)
        self.assertEqual((g.kind, g.uid, g.mode, g.text), ("present", 0, 0o644, text))
        self.assertEqual(pathlib.Path(self.f.tx_file).read_text(), text)
        self.assertEqual(os.stat(self.f.tx_file).st_mode & 0o777, 0o644, "chmod 0644 before the mv: mktemp makes 0600")
        self.assertEqual([x for x in os.listdir(os.path.dirname(self.f.tx_file)) if x.startswith(".tx-enabled.")], [],
                         "no temporary file is left")
        g = self.unit.gate("read")
        self.assertEqual((g.kind, g.text), ("present", text))
        g = self.unit.gate("remove")
        self.assertEqual(g.kind, "absent")
        self.assertFalse(os.path.exists(self.f.tx_file))
        self.assertEqual(self.f.gate_ops(), ["read", "write", "read", "remove"])
        for c in self.f.calls(self.f.gate_log):
            self.assertIn("BatchMode=yes", c["argv"])
            self.assertEqual(c["argv"][-1], "test@pi", "the unit's own login, as the tune's")

    def test_gate_scripts_write_through_sudo_n_and_read_the_pis_own_setting(self):
        for op, script in radio_head.GATE_SCRIPTS.items():
            self.assertTrue(script.startswith(f"# gale-rx gate: {op}\n"))
            self.assertIn(". /etc/draws-station/station.env", script)
            self.assertIn('f="${TX_ENABLE_FILE:?', script)
        w = radio_head.GATE_SCRIPTS["write"]
        for part in ('sudo -n mktemp', 'sudo -n tee -- "$t"', 'sudo -n chmod 0644 -- "$t"', 'sudo -n mv -f -- "$t" "$f"'):
            self.assertIn(part, w)
        self.assertLess(w.index("chmod 0644"), w.index("mv -f"))
        self.assertIn('sudo -n rm -f -- "$f"', radio_head.GATE_SCRIPTS["remove"])

    def test_gate_reports_a_link_another_owner_and_failures(self):
        target = os.path.join(self.d, "elsewhere")
        pathlib.Path(target).write_text("marker = DUMMY_LOAD_CONFIRMED\n")
        os.symlink(target, self.f.tx_file)
        self.assertEqual(self.unit.gate("read").kind, "link")
        os.remove(self.f.tx_file)
        self.f.put_gate("x = y\n", 0o664)
        os.environ["FAKE_PI_UID"] = "1000"
        g = self.unit.gate("read")
        self.assertEqual((g.kind, g.uid, g.mode), ("present", 1000, 0o664))
        os.environ.pop("FAKE_PI_UID")
        for code, words in (("255", "ssh to the unit failed"), ("1", "exit 1")):
            os.environ["FAKE_GATE_FAIL"] = code
            with self.assertRaises(radio_head.GateError) as e:
                self.unit.gate("read")
            self.assertIn(words, str(e.exception))
        os.environ.pop("FAKE_GATE_FAIL")
        with self.assertRaises(ValueError):
            self.unit.gate("write")


def short_runtime_dir(test):
    # Keep OpenSSH's socket and bind suffix short even in a deep worktree.
    directory = tempfile.TemporaryDirectory(prefix="held-ssh-")
    test.addCleanup(directory.cleanup)
    fd = os.open(directory.name, os.O_DIRECTORY)
    test.addCleanup(os.close, fd)
    return f"/proc/{os.getpid()}/fd/{fd}"


class HeldOpen(unittest.TestCase):
    """Held-open ssh (Alex, 2026-12-01): every order to the unit rides one master connection through
    tools/draws_ssh_held, and goes over plain ssh where the master's directory cannot be used."""

    KEYS = ("FAKE_UNIT_LOG", "FAKE_SEND_LOG", "FAKE_SEND_EXIT", "FAKE_HOLD_MASTER", "FAKE_HOLD_LOG", "FAKE_GATE_LOG",
            "FAKE_PI_ENV", "FAKE_PI_BIN")

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="radio-head-hold-", dir=os.environ.get("TMPDIR"))
        self.addCleanup(shutil.rmtree, self.d, True)
        self.f = Fakes(self.d)
        self.saved = {k: os.environ.get(k) for k in self.KEYS}
        self.addCleanup(self.restore)
        self.hold_log = os.path.join(self.d, "hold.jsonl")
        os.environ.update(FAKE_UNIT_LOG=self.f.unit_log, FAKE_SEND_LOG=self.f.send_log, FAKE_HOLD_LOG=self.hold_log,
                          **self.f.env())
        # The master's directory: short, since a Unix socket's path is at most 107 bytes with ssh's suffix
        self.run_dir = short_runtime_dir(self)
        self.hold = radio_head.Hold(os.path.join(self.run_dir, "m.ssh"), 600)
        self.unit = radio_head.DrawsUnit(self.f.envfile, send_bin=self.f.send, env={"DRAWS_SSH": self.f.ssh}, hold=self.hold)

    def restore(self):
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def test_the_socket_path_is_checked(self):
        self.assertIsNone(self.hold.refusal())
        self.assertIn("does not exist", radio_head.Hold(os.path.join(self.run_dir, "no", "m.ssh")).refusal())
        os.chmod(self.run_dir, 0o770)
        self.assertIn("not this user's alone", self.hold.refusal())
        os.chmod(self.run_dir, 0o700)
        long = os.path.join(self.run_dir, "x" * 100)
        self.assertIn("too long", radio_head.Hold(long).refusal())

    def test_hold_path_prefers_the_runtime_dir_and_never_tmp(self):
        priv = os.path.join(self.d, "priv")
        self.assertEqual(radio_head.hold_path(self.run_dir, priv), os.path.join(self.run_dir, "gale-rx-draws.ssh"))
        self.assertEqual(radio_head.hold_path(None, priv), os.path.join(priv, "gale-rx-draws.ssh"))
        self.assertEqual(radio_head.hold_path(os.path.join(self.d, "gone"), priv), os.path.join(priv, "gale-rx-draws.ssh"))
        self.assertEqual(radio_head.hold_path("/tmp", priv), os.path.join(priv, "gale-rx-draws.ssh"))

    def test_the_helpers_run_ssh_through_the_held_open_wrapper(self):
        e = self.unit.child_env()
        self.assertEqual((e["DRAWS_SSH"], e["DRAWS_SSH_REAL"], e["DRAWS_SSH_CONTROL"], e["DRAWS_SSH_PERSIST"]),
                         (radio_head.HELD_SSH, self.f.ssh, self.hold.control, "600"))
        plain = radio_head.DrawsUnit(self.f.envfile, send_bin=self.f.send, env={"DRAWS_SSH": self.f.ssh})
        self.assertEqual(plain.child_env()["DRAWS_SSH"], self.f.ssh)
        self.assertNotIn("DRAWS_SSH_CONTROL", plain.child_env())
        os.chmod(self.run_dir, 0o777)
        self.assertEqual(self.unit.child_env()["DRAWS_SSH"], self.f.ssh, "a directory that cannot be used: plain ssh")

    def test_the_wrapper_adds_the_master_options_or_runs_plain_ssh(self):
        echo = os.path.join(self.d, "echo-ssh")
        write(echo, '#!/bin/sh\nprintf "%s\\n" "$@"\n', 0o755)

        def run(control):
            env = dict(os.environ, DRAWS_SSH_REAL=echo, DRAWS_SSH_CONTROL=control, DRAWS_SSH_PERSIST="600")
            return subprocess.run([radio_head.HELD_SSH, "-T", "pi", "true"], capture_output=True, text=True,
                                  env=env, check=True).stdout.splitlines()
        self.assertEqual(run(self.hold.control), ["-o", "ControlMaster=auto", "-o", f"ControlPath={self.hold.control}",
                                                  "-o", "ControlPersist=600", "-T", "pi", "true"])
        self.assertEqual(run(os.path.join(self.d, "no", "m.ssh")), ["-T", "pi", "true"])
        self.assertEqual(run(""), ["-T", "pi", "true"])

    def test_copy_end(self):
        write(self.f.ssh, '#!/bin/sh\ncat > "$FAKE_UNIT_LOG"\n', 0o755)
        write(self.f.send, '''#!/bin/bash
"$DRAWS_SSH" -T pi 'cat > .x.part' < "$2" || exit 10
echo '{"event":"tx"}'
''', 0o755)
        wav = os.path.join(self.d, "b.wav")
        pathlib.Path(wav).write_bytes(b"RIFF burst")
        out = self.unit.send(wav, 10, ale_answer=True)
        self.assertTrue(out.keyed)
        self.assertEqual(pathlib.Path(self.f.unit_log).read_bytes(), b"RIFF burst")
        times = gale_rx.unit_times(out.started, None, out)
        self.assertLessEqual(times["send_start"], times["copy_end"])
        self.assertLessEqual(times["copy_end"], times["send_end"])

    def test_every_order_rides_the_master(self):
        self.unit.tune(DIAL, "DIG")
        self.assertIn(f"ControlPath={self.hold.control}", self.f.calls(self.f.unit_log)[-1]["argv"])
        self.f.put_gate("x\n")
        self.unit.gate("read")
        self.assertIn("ControlMaster=auto", self.f.calls(self.f.gate_log)[-1]["argv"])
        wav = os.path.join(self.d, "b.wav")
        pathlib.Path(wav).write_bytes(b"RIFF burst")
        os.environ["FAKE_SEND_EXIT"] = "0"
        self.unit.send(wav, 10)
        sent = self.f.calls(self.f.send_log)[-1]
        self.assertEqual((sent["ssh"], sent["control"]), (radio_head.HELD_SSH, self.hold.control),
                         "draws-send's copy and send order run the same ssh")

    def test_hold_check_and_the_status_view(self):
        self.assertEqual(self.unit.hold_view(), {"configured": True, "held": None,
                                                 "why": "not checked yet: the first order opens the held-open connection"})
        os.environ["FAKE_HOLD_MASTER"] = "1"
        self.assertIs(self.unit.hold_check(), True)
        self.assertEqual(self.unit.hold_view(), {"configured": True, "held": True, "why": ""})
        argv = self.f.calls(self.hold_log)[-1]["argv"]
        self.assertEqual(argv[argv.index("-O") + 1], "check")
        self.assertIn(f"ControlPath={self.hold.control}", argv)
        os.environ["FAKE_HOLD_MASTER"] = "0"
        self.assertIs(self.unit.hold_check(), False)
        self.assertEqual(self.unit.hold_view()["held"], False)
        self.assertIn("goes over plain ssh", self.unit.hold_view()["why"])
        plain = radio_head.DrawsUnit(self.f.envfile, send_bin=self.f.send, env={"DRAWS_SSH": self.f.ssh})
        self.assertIsNone(plain.hold_check())
        self.assertEqual(plain.hold_view(), {"configured": False, "held": False,
                                             "why": "draws-ssh-hold is not yes in gale-rx.conf"})


class InterlockFile(unittest.TestCase):
    """The interlock's lines, against tests/fixtures/draws-tx-enabled.txt, the format the Pi-side
    check follows (phoenix_nest_mars#5), and gale-key's rules for believing it: no age limit, no day
    limit, and void when the antenna setup changed (Alex, 2026-11-30)."""

    FIXTURE = os.path.join(HERE, "fixtures", "draws-tx-enabled.txt")
    # The antenna setup's hash of the repo's Har table (plans/radios-har.json), with no channel table
    # of record: the fixture's antenna line.
    HAR_ANTENNA = "9b6d96903d5cccee9ce2bedc26ef97c67da93d4d87e226ffab9650889cb8fecb"

    def test_the_fixture_s_antenna_is_the_har_table_s(self):
        with open(os.path.join(EXAMPLE, "plans", "radios-har.json")) as f:
            setup = radio_mode.antenna_setup(json.load(f), radio=UNIT)
        self.assertEqual(radio_mode.antenna_hash(setup), self.HAR_ANTENNA)

    def test_the_lines_are_the_fixture_s_field_for_field(self):
        now = T.t("2026-11-30T12:00:00Z")
        self.assertEqual(gale_rx.unit_interlock_text("draws857", "har", now, self.HAR_ANTENNA),
                         pathlib.Path(self.FIXTURE).read_text())

    def test_believed_only_as_gale_key_believes_a_marker(self):
        text = pathlib.Path(self.FIXTURE).read_text()
        same = (self.HAR_ANTENNA, None)
        ok = radio_head.Gate("present", 0, 0o644, text)
        self.assertIsNone(gale_rx.unit_interlock_why(ok, "draws857", "har", same))
        unknown = (None, "the radio table /x: there is no such file: the antenna setup is not known")
        for g, radio, host, antenna, words in (
                (None, "draws857", "har", same, "not been read"),
                (radio_head.Gate("absent"), "draws857", "har", same, "no tx-enabled file"),
                (radio_head.Gate("link"), "draws857", "har", same, "a link"),
                (radio_head.Gate("present", 1000, 0o644, text), "draws857", "har", same, "not root's"),
                (radio_head.Gate("present", 0, 0o646, text), "draws857", "har", same, "writable by others"),
                (ok, "ft897d", "har", same, "another radio"),
                (ok, "draws857", "gangleri", same, "another host"),
                (ok, "draws857", "har", ("0" * 64, None), radio_mode.ANTENNA_CHANGED),
                (ok, "draws857", "har", unknown, "the antenna setup is not known"),
                (radio_head.Gate("present", 0, 0o644, text.replace(f"antenna = {self.HAR_ANTENNA}\n", "")),
                 "draws857", "har", same, radio_mode.ANTENNA_NONE),
                (radio_head.Gate("present", 0, 0o644, text.replace("date = 2026-11-30", "date = today")),
                 "draws857", "har", same, "no 'date = YYYY-MM-DD' line"),
                (radio_head.Gate("present", 0, 0o644, text.replace("written = 2026-11-30T12:00:00Z", "written = x")),
                 "draws857", "har", same, "no 'written = "),
                # No clock is read: a file written a month ago, or ahead of this clock, holds.
                (radio_head.Gate("present", 0, 0o644, text.replace("2026-11-30", "2026-10-30")), "draws857", "har",
                 same, None),
                (radio_head.Gate("present", 0, 0o644, text.replace("2026-11-30", "2027-01-01")), "draws857", "har",
                 same, None)):
            why = gale_rx.unit_interlock_why(g, radio, host, antenna)
            if words is None:
                self.assertIsNone(why)
            else:
                self.assertIn(words, why or "", words)
        self.assertFalse(hasattr(gale_rx, "UNIT_INTERLOCK_MAX_AGE_S"))
        self.assertFalse(hasattr(gale_rx, "UNIT_INTERLOCK_SKEW_S"))


class Table(unittest.TestCase):
    """The radio table's row for a radio head."""

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="radio-head-table-")
        self.p = os.path.join(self.d, "radios.json")

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def load(self, obj):
        write(self.p, json.dumps(obj), 0o644)
        return gale_rx.load_radio_table(self.p, os.getuid())

    def test_a_unit_row_loads_and_is_the_radio_the_controller_keys(self):
        radios = self.load(UNIT_TABLE)
        self.assertEqual(gale_rx.cat_radio_of(radios), UNIT)

    def test_a_unit_row_keys_through_draws_send_only(self):
        for change in ({"ptt": "gale-key"}, {"transmit": False}, {"modes": ["USB"]}, {"driver_file": "ft857d.json"}):
            t = json.loads(json.dumps(UNIT_TABLE))
            t["radios"][0].update(change)
            with self.assertRaises(gale_rx.Refused, msg=change):
                self.load(t)

    def test_the_repo_s_har_table_loads(self):
        radios = gale_rx.load_radio_table(self.copy_har(), os.getuid())
        self.assertEqual(gale_rx.cat_radio_of(radios), UNIT)

    def copy_har(self):
        write(self.p, pathlib.Path(EXAMPLE, "plans", "radios-har.json").read_text(), 0o644)
        return self.p


class FakeCore:
    """The core's local API for one test: {"cmd":"status"} or {"cmd":"emcon"} -> {"ok":true,"emcon":EMCON};
    silent: accepts and closes with no answer. The controller asks it for EMCON just before each send, and
    the short request each second while a frame is on its way."""

    def __init__(self):
        import socketserver
        import threading
        self.emcon, self.silent, self.asked = False, False, 0
        core = self

        class H(socketserver.StreamRequestHandler):
            def handle(self):
                line = self.rfile.readline()
                core.asked += 1
                if core.silent or json.loads(line).get("cmd") not in ("status", "emcon"):
                    return
                self.wfile.write((json.dumps({"ok": True, "emcon": core.emcon}) + "\n").encode())

        self.srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), H)
        self.srv.daemon_threads = True
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


class Run(T.Base):
    """gale-rx run with the 857Draws unit as its radio: the schedule's tune, SIS from the core,
    the claim, draws-setfreq, the burst, draws-send, and the SIS answer. The controller tests'
    helpers are borrowed, not their tests."""

    cgroup, stop, ask, wait, client, status = (
        T.Controller.cgroup, T.Controller.stop, T.Controller.ask, T.Controller.wait, T.Controller.client,
        T.Controller.status)

    def tearDown(self):
        self.core.close()
        for c in self.clients:
            c.close()
        if self.proc is not None and self.proc.poll() is None:
            self.stop()
        T.Base.tearDown(self)

    def setUp(self):
        T.Base.setUp(self)  # no fake FT-897D: the unit has no port on this host
        self.sock = os.path.join(self.d, "ctl.sock")
        self.proc = None
        self.gale_tx = os.path.join(self.d, "fake_gale_tx.py")
        write(self.gale_tx, FAKE_GALE_TX_WAV, 0o644)
        self.tx_log = os.path.join(self.d, "gale-tx.jsonl")
        self.fake_proc = os.path.join(self.d, "proc")
        self.cgroup(T.CORE_UNIT)
        self.clients = []
        self.f = Fakes(self.d)
        self.core = FakeCore()
        with open(self.host_conf, "a") as f:
            f.write(f"core-api = 127.0.0.1:{self.core.port}\n")
        write(self.radio_table, json.dumps(UNIT_TABLE), 0o644)
        write(os.path.join(self.d, "asound", "Draws857", "id"), "Draws857\n", 0o644)
        self.env.update(GALE_RX_PROC=self.fake_proc, GALE_RX_DRAWS_SSH=self.f.ssh, FAKE_UNIT_LOG=self.f.unit_log,
                        FAKE_SEND_LOG=self.f.send_log, **self.f.env())
        # No channel table of record, whatever this host has.
        self.channels_dir = os.path.join(self.d, "no-channels")
        # The dummy-load interlock holds on the fake Pi from the test clock's start, so a send keys;
        # the gate's own tests below take it away.
        self.f.put_gate(self.interlock("2026-11-23T01:00:00Z"))

    def antenna(self):
        """The antenna setup's hash as the test's radio table gives it now."""
        h, why = radio_mode.current_antenna_hash(self.radio_table, self.channels_dir, os.getuid(), radio=UNIT)
        self.assertIsNone(why)
        return h

    def edit_table(self, **row):
        t = json.loads(json.dumps(UNIT_TABLE))
        t["radios"][0].update(row)
        write(self.radio_table, json.dumps(t), 0o644)

    def interlock(self, iso, antenna=True, **over):
        text = gale_rx.unit_interlock_text(UNIT, gale_rx.gate_host(), T.t(iso),
                                           self.antenna() if antenna is True else antenna)
        for k, v in over.items():
            text = "".join(f"{k} = {v}\n" if ln.startswith(k + " =") else ln + "\n" for ln in text.splitlines())
        return text

    def start(self, clock="2026-11-23T01:00:00Z,1", until=None, **conf):
        self.conf(**{"control-socket": self.sock, "core-unit": T.CORE_UNIT, "core-cgroup": T.CORE_CGROUP,
                     "gale-tx": self.gale_tx, "audio-card": "Draws857", "scu17-serial": "",
                     "draws-upstream-env": self.f.envfile, "draws-send": self.f.send,
                     "channels-dir": self.channels_dir, **conf})
        self.assertEqual(self.run_tool("refresh-schedule").returncode, 0)
        self.proc = self.start_tool("run", env=dict(self.env, GALE_RX_TEST_CLOCK=clock))
        self.wait(lambda: os.path.exists(self.sock) and self.status().get("ok"), "the controller answers")
        if until is not None:
            self.wait(until, "the start condition")

    def unit_row(self, st=None):
        return next(r for r in (st or self.status())["radios"] if r["radio"] == UNIT)

    def tunes(self):
        return self.f.calls(self.f.unit_log)

    def sends(self):
        return self.f.calls(self.f.send_log)

    def on_net(self):
        return any(c["stdin_hz"] == str(T.NET_HZ) for c in self.tunes()) and self.unit_row()["radioChannel"] == "N1"

    def test_held_open_ssh_rides_every_send_and_status_says_so(self):
        run_dir = short_runtime_dir(self)
        self.env.update(XDG_RUNTIME_DIR=run_dir, FAKE_HOLD_MASTER="1")
        self.start(until=self.on_net, **{"draws-ssh-hold": "yes", "draws-ssh-persist": "600"})
        self.assertIn(f"ControlPath={os.path.join(run_dir, 'gale-rx-draws.ssh')}", self.tunes()[-1]["argv"],
                      "the tune rides the master")
        self.assertEqual(self.status()["unit_ssh"]["configured"], True)
        c = self.client(13)
        c.send(b"held frame", ttl=30)
        self.assertEqual(c.read(timeout=30)["type"], sis.S_MANAGEMENT_MSG_INDICATION)
        sent = self.sends()[0]
        self.assertEqual((sent["ssh"], sent["control"]), (radio_head.HELD_SSH, os.path.join(run_dir, "gale-rx-draws.ssh")))
        self.assertEqual(self.status()["last"][0]["unit_times"]["ssh"], "held")
        self.wait(lambda: self.status()["unit_ssh"] == {"configured": True, "held": True, "why": ""},
                  "the master checked after the send")
        self.stop()

    def test_without_held_open_ssh_each_order_is_its_own_session(self):
        self.start(until=self.on_net)
        self.assertEqual(self.status()["unit_ssh"], {"configured": False, "held": False,
                                                     "why": "draws-ssh-hold is not yes in gale-rx.conf"})
        c = self.client(13)
        c.send(b"plain frame", ttl=30)
        self.assertEqual(c.read(timeout=30)["type"], sis.S_MANAGEMENT_MSG_INDICATION)
        self.assertEqual(self.sends()[0]["ssh"], self.f.ssh)
        self.assertEqual(self.status()["last"][0]["unit_times"]["ssh"], "plain")
        self.stop()

    def test_the_held_open_settings_are_checked(self):
        gale_rx.check_ssh_hold({"draws-ssh-hold": "yes", "draws-ssh-persist": "900"})
        for bad in ({"draws-ssh-hold": "maybe"}, {"draws-ssh-persist": "30"}, {"draws-ssh-persist": "9x"}):
            with self.assertRaises(gale_rx.Refused):
                gale_rx.check_ssh_hold(bad)

    def test_the_schedule_tunes_the_unit_through_draws_setfreq(self):
        self.start(until=self.on_net)
        self.assertEqual(self.unit_row()["service"], T.SVC_A)
        self.assertFalse(self.ask({"cmd": "radio"})["ok"], "no gale-key asks for a radio head")
        self.stop()
        logs = pathlib.Path(self.priv, "gale-rx.log").read_text()
        self.assert_no_frequency([("gale-rx.log", logs)])

    def test_operator_send_tunes_sends_and_is_confirmed_after_draws_send(self):
        self.start(until=self.on_net)
        c = self.client(13)
        c.send(b"one frame", ttl=30)
        r = c.read(timeout=30)
        self.assertEqual(r, {"type": sis.S_MANAGEMENT_MSG_INDICATION, "data": b"one frame"})
        sent = self.sends()
        self.assertEqual(len(sent), 1)
        self.assertIsNone(sent[0]["dry"])
        self.assertEqual(os.path.dirname(sent[0]["argv"][0]), os.path.join(self.priv, "unit-tx"))
        last = self.status()["last"][0]
        self.assertEqual((last["result"], last["channel"], last["service"]), ("keyed", "N1", T.SVC_A))
        # The send's claim set the unit again (a radio head is set and read back on every tune).
        self.assertGreaterEqual(sum(1 for x in self.tunes() if x["stdin_hz"] == str(T.NET_HZ)), 2)
        self.wait(lambda: self.unit_row()["claim"] is None, "the release")
        self.assertEqual(os.listdir(os.path.join(self.priv, "unit-tx")), [], "the burst is gone once answered")
        self.stop()

    def test_dry_run_is_rejected_as_not_keyed_with_the_burst_s_sha_checked(self):
        self.start(until=self.on_net, **{"draws-dry-run": "yes"})
        c = self.client(13)
        c.send(b"dry frame", ttl=30)
        r = c.read(timeout=30)
        self.assertEqual(r["type"], sis.S_UNIDATA_REQUEST_REJECTED)
        last = self.status()["last"][0]
        self.assertEqual(last["result"], "refused")
        self.assertIn("dry run", last["why"])
        self.assertEqual(self.sends()[0]["dry"], "1")
        self.stop()
        ev = [e for e in self.log_events() if e.get("event") == "unit-send"]
        self.assertEqual(ev[0]["dry_sha_ok"], True)

    def test_keying_off_on_the_pi_is_rejected(self):
        self.env["FAKE_SEND_EXIT"] = "3"
        self.start(until=self.on_net)
        c = self.client(13)
        c.send(b"frame", ttl=30)
        r = c.read(timeout=30)
        self.assertEqual(r["type"], sis.S_UNIDATA_REQUEST_REJECTED)
        self.assertIn("keying is off", self.status()["last"][0]["why"])
        self.stop()

    def test_may_have_gone_out_gets_no_answer_and_stops_every_later_send(self):
        self.env["FAKE_SEND_EXIT"] = "11"
        self.start(until=self.on_net)
        c = self.client(13)
        c.send(b"first", ttl=30)
        self.wait(lambda: self.status()["last"] and self.status()["last"][0]["result"] == "unknown"
                  and "may have gone out" in self.status()["last"][0]["why"], "the unknown result")
        self.assertIsNone(c.read(timeout=2), "no SIS answer: the core settles it as result unknown")
        c.send(b"second", ttl=30)
        r = c.read(timeout=30)
        self.assertEqual(r["type"], sis.S_UNIDATA_REQUEST_REJECTED)
        self.assertEqual(len(self.sends()), 1, "draws-send is never run again until a restart")
        self.stop()

    def test_a_result_not_known_stops_each_send_until_the_program_starts_again(self):
        """F11 on a frame with no proof of the cut: no send until gale-rx starts again (mARScom-station#178)."""
        with open(self.f.envfile, "a") as f:
            f.write("PI_TXWAV=/nonexistent/draws-txwav\n")  # the cut order's settings
        self.env["FAKE_SEND_SLEEP"] = "4"
        self.start(until=self.on_net)
        c = self.client(13)
        c.send(b"first", ttl=60)
        self.wait(self.sends, "draws-send runs")
        self.core.emcon = True  # F11
        self.wait(lambda: self.status()["last"][0]["result"] == "unknown"
                  and "EMCON" in self.status()["last"][0]["why"], "the result not known")
        self.assertIn(": not known, may have gone out. " + radio_head.HALTED_NOW, self.status()["last"][0]["why"])
        self.core.emcon = False
        c.send(b"second", ttl=60)
        self.assertEqual(c.read(timeout=30)["type"], sis.S_UNIDATA_REQUEST_REJECTED)
        self.assertEqual(self.status()["last"][0]["why"], radio_head.HALTED_LATER)
        self.assertEqual(len(self.sends()), 1, "draws-send is not run")
        self.assertTrue(self.ask({"cmd": "cpu_activity"})["tx"]["unknown"], "the stop is there up to the end")
        old = self.proc.pid
        self.stop()
        self.env["FAKE_SEND_SLEEP"] = "0"
        self.start(until=self.on_net)
        self.assertNotEqual(self.proc.pid, old)
        c = self.client(13)
        c.send(b"third", ttl=60)
        self.assertEqual(c.read(timeout=30), {"type": sis.S_MANAGEMENT_MSG_INDICATION, "data": b"third"})
        self.assertEqual(len(self.sends()), 2)
        self.stop()

    def test_a_dial_off_the_unit_s_list_refuses_the_send(self):
        off = os.path.join(self.d, "unit-off")
        self.env["FAKE_UNIT_OFF_FILE"] = off
        self.start(until=self.on_net)
        pathlib.Path(off).touch()
        c = self.client(13)
        c.send(b"frame", ttl=30)
        r = c.read(timeout=30)
        self.assertEqual(r["type"], sis.S_UNIDATA_REQUEST_REJECTED)
        self.assertIn("exit 8", self.status()["last"][0]["why"])
        self.assertEqual(self.sends(), [], "nothing is sent on a channel the unit did not take")
        self.stop()

    def set_table(self, **keying):
        t = T.service_table(T.SVC_A, **T.SERVICES[T.SVC_A])
        t["keying"].update(keying)
        write(os.path.join(self.services, T.SVC_A + ".json"), json.dumps(t), 0o644)
        return t

    def test_the_burst_is_played_unchanged_with_no_station_id(self):
        # The unit's send path appends nothing (Alex, 2026-11-29: no CW ID; the 2G ALE sounding identifies
        # the station, 141B). Even a table that still names a station_id and an identity file gets the burst
        # the builder made, byte for byte: one second, no gap, no CW.
        sid = {"interval_s": 600, "margin_s": 30, "form": "cw", "wpm": 20, "tone_hz": 1000, "level_dbfs": -10,
               "gap_s": 0.3, "counts": ["air", "first"]}
        self.set_table(station_id=sid)
        write(os.path.join(self.d, "station", "local", "test-svc", "own_address.txt"), "ALEADDR\nTEST1\n")
        copies = os.path.join(self.d, "copies")
        os.makedirs(copies)
        self.env["FAKE_SEND_COPY"] = copies
        self.start(until=self.on_net)
        c = self.client(13)
        c.send(b"one frame", ttl=30)
        self.assertEqual(c.read(timeout=30)["type"], sis.S_MANAGEMENT_MSG_INDICATION)
        sent = self.sends()
        self.assertEqual(len(sent), 1)
        played = os.path.join(copies, sent[0]["sha256"] + ".wav")
        import wave
        with wave.open(played, "rb") as w:
            self.assertEqual(w.getnframes(), w.getframerate(), "the fake gale-tx's one second, nothing appended")
        self.stop()
        self.assertEqual([e for e in self.log_events() if e.get("event") == "unit-id"], [])

    def test_emcon_is_checked_again_at_the_moment_of_the_send(self):
        self.start(until=self.on_net)
        c = self.client(13)
        self.core.emcon = True
        c.send(b"frame", ttl=30)
        self.assertEqual(c.read(timeout=30)["type"], sis.S_UNIDATA_REQUEST_REJECTED)
        self.assertIn("EMCON is on", self.status()["last"][0]["why"])
        self.core.emcon, self.core.silent = False, True
        c.send(b"frame two", ttl=30)
        self.assertEqual(c.read(timeout=30)["type"], sis.S_UNIDATA_REQUEST_REJECTED)
        self.assertIn("EMCON cannot be checked", self.status()["last"][0]["why"])
        self.assertEqual(self.sends(), [], "nothing reaches draws-send under EMCON or without the core")
        self.core.silent = False
        c.send(b"frame three", ttl=30)
        self.assertEqual(c.read(timeout=30)["type"], sis.S_MANAGEMENT_MSG_INDICATION)
        self.stop()

    # -- the gate on STEPS: the dummy-load step and its interlock, the Pi's tx-enabled file
    # (docs/station-controller.md, "Local requests: the steps", "The dummy-load interlock")
    def steps(self):
        return self.ask({"cmd": "steps"})

    def dummy_holds(self):
        return self.steps()["dummy_load"]["ok"]

    def test_steps_on_the_unit_show_the_interlock_and_the_rows_that_do_not_apply(self):
        self.start(until=self.dummy_holds)
        st = self.steps()
        d = st["dummy_load"]
        self.assertEqual((st["ok"], st["next"], st["held"], st["ptt"]), (True, None, None, None))
        self.assertEqual((d["ok"], d["why"], d["applies"], d["written"], d["attested"]),
                         (True, "", True, "2026-11-23T01:00:00Z", "agent"))
        self.assertIsNone(d["left_s"])
        for step in ("bench", "ptt_line", "first_on_air"):
            self.assertEqual((st[step]["ok"], st[step]["applies"], st[step]["why"]),
                             (False, False, gale_rx.UNIT_STEP_WHY[step]), step)
            r = self.ask({"cmd": "step_prepare", "step": step, "service": T.SVC_A})
            self.assertEqual((r["ok"], r["reason"]), (False, gale_rx.UNIT_STEP_WHY[step]), step)
            r = self.ask({"cmd": "step", "step": step, "token": "T", "phrase": "y"})
            self.assertEqual((r["ok"], r["reason"]), (False, gale_rx.UNIT_STEP_WHY[step]), step)
        for req in ({"cmd": "step_prepare", "step": "ptt_line_clear"},
                    {"cmd": "step", "step": "ptt_line_clear", "token": "T", "phrase": "CLEAR"}):
            r = self.ask(req)
            self.assertEqual((r["ok"], r["reason"]), (False, gale_rx.UNIT_STEP_WHY["ptt_line"]), req)
        self.assertTrue(os.path.exists(self.f.tx_file))
        self.assertNotIn("note", st)
        self.assert_no_frequency([("steps", json.dumps(st))])
        self.stop()

    def test_the_dummy_load_step_opens_the_gate_and_a_send_then_keys(self):
        os.remove(self.f.tx_file)
        self.start(until=lambda: "no tx-enabled file" in self.steps()["dummy_load"]["why"])
        self.assertEqual(self.steps()["next"], "dummy_load")
        c = self.client(13)
        c.send(b"before", ttl=30)
        self.assertEqual(c.read(timeout=30)["type"], sis.S_UNIDATA_REQUEST_REJECTED)
        self.assertIn("the dummy-load interlock does not hold (no tx-enabled file", self.status()["last"][0]["why"])
        self.assertEqual(self.sends(), [], "nothing reaches draws-send without the interlock")
        # Too soon, then a wrong answer: each spends its token and writes nothing.
        p = self.ask({"cmd": "step_prepare", "step": "dummy_load"})
        self.assertEqual((p["ok"], p["step"], p["question"], p["phrase"], p["expires_s"]),
                         (True, "dummy_load", "The radio's antenna output goes to a dummy load, now.", "DUMMY LOAD", 120.0))
        self.assertEqual(p["confirm"], {"kind": "step", "step": "dummy_load", "question": p["question"],
                                        "phrase": "DUMMY LOAD"})
        r = self.ask({"cmd": "step", "step": "dummy_load", "token": p["token"], "phrase": "DUMMY LOAD"})
        self.assertIn("too soon", r["reason"])
        r = self.ask({"cmd": "step", "step": "dummy_load", "token": p["token"], "phrase": "DUMMY LOAD"})
        self.assertIn("no operator confirmation", r["reason"], "the token is spent")
        p = self.ask({"cmd": "step_prepare", "step": "dummy_load"})
        time.sleep(0.6)
        r = self.ask({"cmd": "step", "step": "dummy_load", "token": p["token"], "phrase": "dummy load"})
        self.assertIn("the typed answer is not DUMMY LOAD", r["reason"])
        self.assertFalse(os.path.exists(self.f.tx_file))
        p = self.ask({"cmd": "step_prepare", "step": "dummy_load"})
        time.sleep(0.6)
        r = self.ask({"cmd": "step", "step": "dummy_load", "token": p["token"], "phrase": "DUMMY LOAD"})
        self.assertEqual((r["ok"], r["exit"], r["step"], r["marker"]["name"]), (True, 0, "dummy_load", "DUMMY_LOAD_CONFIRMED"))
        kv = gale_rx.interlock_kv(pathlib.Path(self.f.tx_file).read_text())
        self.assertEqual(kv["written"], r["marker"]["written"])
        self.assertEqual((kv["radio"], kv["host"], kv["attested"], kv["by"], kv["antenna"]),
                         (UNIT, gale_rx.gate_host(), "agent", "kiosk step", self.antenna()))
        self.assertEqual(kv["date"], kv["written"][:10], "the Pi's check: date and written on one day")
        self.assertEqual(os.stat(self.f.tx_file).st_mode & 0o777, 0o644)
        st = self.steps()
        self.assertEqual((st["dummy_load"]["ok"], st["next"]), (True, None))
        c.send(b"after", ttl=30)
        self.assertEqual(c.read(timeout=30)["type"], sis.S_MANAGEMENT_MSG_INDICATION)
        self.assertEqual(len(self.sends()), 1)
        # The send's phase times on status.last (T3's order-to-air measurement): this host's in order,
        # then the Pi's from draws-txwav's tx line.
        ut = self.status()["last"][0]["unit_times"]
        here = [ut[k] for k in ("order", "gate_end", "send_start", "send_end")]
        self.assertTrue(all(radio_head.TX_TIME_RE.fullmatch(x) for x in here), ut)
        self.assertEqual(here, sorted(here), "order, the interlock read, draws-send started and ended")
        self.assertEqual((ut["ptt_on"], ut["ptt_off"], ut["audio_s"]),
                         ("2026-12-01T01:00:00.100Z", "2026-12-01T01:00:01.350Z", 1.0))
        self.assertEqual(self.f.gate_ops()[-1], "read", "the interlock is read back from the Pi before draws-send")
        self.stop()
        logs = pathlib.Path(self.priv, "gale-rx.log").read_text()
        self.assert_no_frequency([("gale-rx.log", logs)])
        self.assertEqual([e["attested"] for e in self.log_events() if e.get("event") == "unit-gate-opened"], ["agent"])

    def test_an_interlock_from_another_day_holds_and_the_send_keys(self):
        # Written days before the test clock's start: no age limit and no day limit.
        self.f.put_gate(self.interlock("2026-11-20T09:00:00Z"))
        self.start(until=self.dummy_holds)
        c = self.client(13)
        c.send(b"frame", ttl=30)
        self.assertEqual(c.read(timeout=30)["type"], sis.S_MANAGEMENT_MSG_INDICATION)
        self.assertEqual(len(self.sends()), 1)
        self.assertTrue(os.path.exists(self.f.tx_file))
        self.stop()

    def test_an_interlock_on_another_antenna_setup_is_removed_and_refuses_the_send(self):
        # Confirmed on another antenna setup (or before the setup was recorded): gale-rx removes it at start.
        self.f.put_gate(self.interlock("2026-11-23T01:00:00Z", antenna="0" * 64))
        self.start(until=lambda: not os.path.exists(self.f.tx_file))
        st = self.steps()
        self.assertEqual((st["dummy_load"]["ok"], st["next"]), (False, "dummy_load"))
        c = self.client(13)
        c.send(b"frame", ttl=30)
        self.assertEqual(c.read(timeout=30)["type"], sis.S_UNIDATA_REQUEST_REJECTED)
        self.assertIn("the dummy-load interlock does not hold", self.status()["last"][0]["why"])
        self.assertEqual(self.sends(), [])
        self.stop()
        closed = [e for e in self.log_events() if e.get("event") == "unit-gate-closed"]
        self.assertTrue(closed and closed[0]["ok"] and radio_mode.ANTENNA_CHANGED in closed[0]["why"], closed)

    def test_the_interlock_holds_past_the_hour_and_is_void_after_the_radio_row_changes(self):
        # The clock runs 120 times fast: 40 s of test time is 80 min, and the file still holds.
        self.start(clock="2026-11-23T01:00:00Z,120", until=self.dummy_holds)
        time.sleep(40)
        self.assertTrue(self.dummy_holds(), "no age limit")
        self.assertTrue(os.path.exists(self.f.tx_file))
        # The antenna setup changes: the radio's row in the radio table. Void, and removed from the Pi.
        self.edit_table(hfPortDescr="the 857Draws unit (test), now on another feed line")
        self.wait(lambda: not os.path.exists(self.f.tx_file), "the void's removal", timeout=30)
        st = self.steps()
        self.assertEqual((st["dummy_load"]["ok"], st["next"]), (False, "dummy_load"))
        self.assertIn(radio_mode.ANTENNA_CHANGED,
                      next(e for e in self.log_events() if e.get("event") == "unit-gate-closed")["why"])
        c = self.client(13)
        c.send(b"frame", ttl=30)
        self.assertEqual(c.read(timeout=30)["type"], sis.S_UNIDATA_REQUEST_REJECTED)
        self.assertEqual(self.sends(), [])
        p = self.ask({"cmd": "step_prepare", "step": "dummy_load"})
        time.sleep(0.6)
        r = self.ask({"cmd": "step", "step": "dummy_load", "token": p["token"], "phrase": "DUMMY LOAD"})
        self.assertTrue(r["ok"], r)
        self.assertTrue(os.path.exists(self.f.tx_file), "confirming it again is the step again")
        self.assertTrue(self.dummy_holds())
        self.stop()

    def test_the_clear_step_removes_the_gate_and_the_send_is_then_refused(self):
        self.start(until=self.dummy_holds)
        p = self.ask({"cmd": "step_prepare", "step": "dummy_load_clear"})
        self.assertEqual((p["ok"], p["step"], p["question"], p["phrase"]),
                         (True, "dummy_load_clear", gale_rx.UNIT_CLEAR_QUESTION, "CLEAR"), p)
        time.sleep(0.6)
        r = self.ask({"cmd": "step", "step": "dummy_load_clear", "token": p["token"], "phrase": "DUMMY LOAD"})
        self.assertIn("the typed answer is not CLEAR", r["reason"])
        self.assertTrue(os.path.exists(self.f.tx_file))
        d = self.ask({"cmd": "step_prepare", "step": "dummy_load"})
        time.sleep(0.6)
        r = self.ask({"cmd": "step", "step": "dummy_load_clear", "token": d["token"], "phrase": "CLEAR"})
        self.assertIn("another question", r["reason"], "a dummy-load token is not a clear's")
        p = self.ask({"cmd": "step_prepare", "step": "dummy_load_clear"})
        time.sleep(0.6)
        r = self.ask({"cmd": "step", "step": "dummy_load_clear", "token": p["token"], "phrase": "CLEAR"})
        self.assertEqual(r, {"ok": True, "exit": 0, "step": "dummy_load_clear"})
        self.assertFalse(os.path.exists(self.f.tx_file))
        st = self.steps()
        self.assertEqual((st["dummy_load"]["ok"], st["next"]), (False, "dummy_load"))
        c = self.client(13)
        c.send(b"frame", ttl=30)
        self.assertEqual(c.read(timeout=30)["type"], sis.S_UNIDATA_REQUEST_REJECTED)
        self.assertEqual(self.sends(), [])
        r = self.ask({"cmd": "step_prepare", "step": "dummy_load_clear"})
        self.assertEqual((r["ok"], r["reason"]), (False, gale_rx.UNIT_NOTHING_TO_CLEAR))
        self.stop()

    def test_a_file_not_written_by_the_step_is_not_believed_and_is_removed(self):
        for text, mode, uid, words in (("", 0o644, "0", "names no DUMMY_LOAD_CONFIRMED"),
                                       (self.interlock("2026-11-23T01:00:00Z"), 0o664, "0", "writable by others"),
                                       (self.interlock("2026-11-23T01:00:00Z"), 0o644, "1000", "not root's"),
                                       (self.interlock("2026-11-23T01:00:00Z", host="gangleri"), 0o644, "0",
                                        "another host")):
            with self.subTest(words=words):
                self.f.put_gate(text, mode)
                self.env["FAKE_PI_UID"] = uid
                self.start(until=lambda: not os.path.exists(self.f.tx_file))
                closed = [e for e in self.log_events() if e.get("event") == "unit-gate-closed"]
                self.assertIn(words, closed[-1]["why"])
                self.stop()

    def test_a_gate_that_cannot_be_read_refuses_the_send(self):
        self.env["FAKE_GATE_FAIL"] = "255"
        self.start(until=lambda: "ssh to the unit failed" in self.steps()["dummy_load"]["why"])
        self.assertTrue(os.path.exists(self.f.tx_file), "a file that cannot be read is not judged")
        c = self.client(13)
        c.send(b"frame", ttl=30)
        self.assertEqual(c.read(timeout=30)["type"], sis.S_UNIDATA_REQUEST_REJECTED)
        self.assertIn("ssh to the unit failed", self.status()["last"][0]["why"])
        self.assertEqual(self.sends(), [])
        self.stop()

    def test_dry_run_says_so_on_steps_and_asks_the_gate_nothing_at_the_send(self):
        self.start(until=self.dummy_holds, **{"draws-dry-run": "yes"})
        self.assertEqual(self.steps()["note"], gale_rx.UNIT_DRY_NOTE)
        n = len(self.f.gate_ops())
        c = self.client(13)
        c.send(b"dry", ttl=30)
        self.assertEqual(c.read(timeout=30)["type"], sis.S_UNIDATA_REQUEST_REJECTED)
        self.assertIn("dry run", self.status()["last"][0]["why"])
        self.assertEqual(len(self.f.gate_ops()), n, "a dry run contacts nothing")
        self.stop()

    def test_preflight_and_check_for_a_radio_head(self):
        self.conf(**{"audio-card": "Draws857", "scu17-serial": "", "draws-upstream-env": self.f.envfile,
                     "draws-send": self.f.send})
        p = self.run_tool("preflight")
        out = json.loads(p.stdout)
        self.assertTrue(out["unit"].startswith("ok"), out)
        self.assertEqual(out["ssh_hold"], "ok: no, every order opens its own ssh session")
        base = {"audio-card": "Draws857", "scu17-serial": "", "draws-upstream-env": self.f.envfile, "draws-send": self.f.send}
        self.conf(**base, **{"draws-ssh-hold": "yes"})
        self.assertEqual(json.loads(self.run_tool("preflight").stdout)["ssh_hold"],
                         "ok: yes, every order rides one held-open connection")
        self.conf(**base)
        self.assertNotIn("cat_port", out)
        self.assertNotIn("scu17", out)
        c = json.loads(self.run_tool("check").stdout)
        self.assertTrue(c["cat_port"].startswith("none: radio draws857 is a radio head"), c)
        self.assertEqual(c["radio_table"]["radio_heads"], [UNIT])
        write(self.f.envfile, "# nothing\n", 0o644)
        out = json.loads(self.run_tool("preflight").stdout)
        self.assertFalse(out["ok"])
        self.assertIn("DRAWS_PI_HOST", out["unit"])


if __name__ == "__main__":
    unittest.main()
