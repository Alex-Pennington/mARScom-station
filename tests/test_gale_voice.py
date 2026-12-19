#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for tools/gale_voice.py (Codec2 voice as a 110A payload) and gale-term's Voice
view (w).

  python3 -I tests/test_gale_voice.py

Most tests run c2enc, c2dec and gale-tx as stand-ins written here, so they need no Codec2
and no modem. VoiceLoopback runs the real ones: Codec2 from GALE_CODEC2_ROOT (or
GALE_C2ENC/GALE_C2DEC, or c2enc and c2dec on PATH) and m110a_tx_file and m110a_rx from
GALE_M110A_TX_FILE and GALE_M110A_RX (or ~/.local/lib/greybeard-ale); it is skipped
without them. Every fixture is made in a fresh directory under $TMPDIR. Stations and
channels are made up, as in tests/test_gale_term.py. Audio is played only to ALSA's null
device.
"""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import wave

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(REPO, "tools"))
sys.path.insert(0, HERE)

import gale_ctl  # noqa: E402
import gale_term  # noqa: E402
import gale_voice  # noqa: E402
import test_gale_term as tgt  # noqa: E402  (fixtures: ScreenBase, modems_capture, verdict, FAKE_GALE_TX)

VOICE = os.path.join(REPO, "tools", "gale_voice.py")
HEADER = b"\xc0\xde\xc2\x01\x02\x05\x00"  # Codec2 1.2, mode 5 (1200), no flags


def c2(frames, fill=0x5A):
    """A made-up Codec2 1200 payload of n frames (6 bytes each)."""
    return HEADER + bytes([fill]) * (6 * frames)


# Stand-ins for c2enc and c2dec with the real ones' arguments (MODE IN OUT) and file
# formats: c2enc writes the .c2 header and 6 bytes per 320 samples, c2dec 320 samples per
# frame. The bytes depend on the input, so a changed bit shows.
FAKE_C2ENC = """#!{exe}
import hashlib, sys
mode, src, dst = sys.argv[1:4]
assert mode == "1200", mode
pcm = open(src, "rb").read()
out = bytearray(b"\\xc0\\xde\\xc2\\x01\\x02\\x05\\x00")
for i in range(len(pcm) // 640):
    out += hashlib.sha256(pcm[640 * i:640 * i + 640]).digest()[:6]
open(dst, "wb").write(bytes(out))
"""
FAKE_C2DEC = """#!{exe}
import sys
mode, src, dst = sys.argv[1:4]
d = open(src, "rb").read()[7:]
out = bytearray()
for i in range(len(d) // 6):
    out += bytes([d[6 * i], 0]) * 320
open(dst, "wb").write(bytes(out))
"""
FAKE_TX_REFUSES = """#!{exe}
import sys
sys.stderr.write("gale-tx: the payload holds the 110A EOM bit pattern at bit 7\\n")
sys.exit(2)
"""


def write_wav(path, secs, rate=8000, ch=1, width=2, freq=440):
    import math
    n = int(secs * rate)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with wave.open(path, "wb") as w:
        w.setnchannels(ch)
        w.setsampwidth(width)
        w.setframerate(rate)
        if width == 2:
            fr = b"".join(int(8000 * math.sin(2 * math.pi * freq * i / rate)).to_bytes(2, "little", signed=True) * ch
                          for i in range(n))
        else:
            fr = bytes([128]) * n * ch
        w.writeframes(fr)
    return path


def pcm_of(path):
    with wave.open(path, "rb") as w:
        return w.readframes(w.getnframes())


class FakeCoders:
    """Mixin: stand-in c2enc and c2dec (and gale-tx) under the test's directory, put in the
    environment for this test only."""

    def script(self, name, text):
        p = self.path("bin", name)
        with open(p, "w") as f:
            f.write(text.format(exe=sys.executable))
        os.chmod(p, 0o755)
        return p

    def fake_coders(self):
        env = {"GALE_C2ENC": self.script("c2enc", FAKE_C2ENC), "GALE_C2DEC": self.script("c2dec", FAKE_C2DEC)}
        self.set_env(env)
        return env

    def set_env(self, env):
        for k, v in env.items():
            old = os.environ.get(k)
            self.addCleanup(lambda k=k, old=old: os.environ.pop(k, None) if old is None
                            else os.environ.__setitem__(k, old))
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def no_coders(self):
        self.set_env({"GALE_C2ENC": self.path("bin", "none-c2enc"), "GALE_C2DEC": self.path("bin", "none-c2dec"),
                      "GALE_CODEC2_ROOT": None})

    def fake_tx(self, text=tgt.FAKE_GALE_TX):
        return self.script("gale-tx", text)


class Payload(unittest.TestCase):
    """The payload format: a Codec2 file with its 7-byte header."""

    def test_header(self):
        h = gale_voice.parse_header(c2(10))
        self.assertEqual((h["mode"], h["bits"], h["frame_bytes"], h["frame_s"], h["version"]),
                         ("1200", 48, 6, 0.04, "1.2"))
        self.assertEqual(gale_voice.info(c2(150)), {"codec2": "1200", "frames": 150, "seconds": 6.0, "bytes": 907,
                                                    "version": "1.2"})
        self.assertEqual(gale_voice.describe(c2(25)), "voice Codec2 1200, 1.0 s")
        self.assertEqual(gale_voice.info(c2(10) + b"\x01\x02")["frames"], 10)  # a part frame is not counted

    def test_not_codec2(self):
        for data in (b"", b"\xc0\xde", b"\xc0\xde\xc2\x01\x02", b"FAKE TEXT MESSAGE", b"\xc0\xde\xc3\x01\x02\x05\x00",
                     b"\xc0\xde\xc2\x01\x02\x07\x00" + bytes(12), None):  # 7: no such mode
            self.assertIsNone(gale_voice.parse_header(data), data)
            self.assertIsNone(gale_voice.describe(data), data)

    def test_modes(self):
        self.assertEqual(gale_voice.MODES, ("1200S", "1200L", "2400S"))
        self.assertEqual(gale_voice.CODEC2_MODE, "1200")
        # Codec2 1200 fills 110A 1200 bps: 6 bytes per 40 ms.
        self.assertEqual(6 * 8 / 0.040, 1200)


class Cli(tgt.Base, FakeCoders):
    """gale-voice from the shell, with stand-in coders."""

    def run_voice(self, *args):
        return subprocess.run([sys.executable, "-I", VOICE, *map(str, args)], capture_output=True, text=True,
                              timeout=120)

    def test_encode_decode(self):
        self.fake_coders()
        sp = write_wav(self.path("in", "s.wav"), 1.0)
        r = self.run_voice("encode", sp, self.path("v.c2"))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["frames"], 25)
        with open(self.path("v.c2"), "rb") as f:
            data = f.read()
        self.assertEqual(data[:7], HEADER)
        self.assertEqual(len(data), 7 + 25 * 6)
        r = self.run_voice("decode", self.path("v.c2"), self.path("d.wav"))
        self.assertEqual(r.returncode, 0, r.stderr)
        with wave.open(self.path("d.wav"), "rb") as w:
            self.assertEqual((w.getframerate(), w.getnchannels(), w.getsampwidth(), w.getnframes()), (8000, 1, 2, 8000))
        r = self.run_voice("info", self.path("v.c2"))
        self.assertEqual(json.loads(r.stdout)["seconds"], 1.0)
        self.assertEqual([n for n in os.listdir(self.d) if n.startswith(".gale-voice.")], [])  # scratch removed

    def test_resample_and_mix(self):
        try:
            import scipy  # noqa: F401
        except ImportError:
            self.skipTest("needs scipy")
        self.fake_coders()
        sp = write_wav(self.path("in", "s48.wav"), 0.5, rate=48000, ch=2)
        r = self.run_voice("encode", sp, self.path("v.c2"))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["frames"], 12)  # 0.5 s at 8 kHz: 4000 samples, 12 whole frames

    def test_refusals_leave_nothing(self):
        self.fake_coders()
        cases = [
            ("8-bit", ["encode", write_wav(self.path("in", "b8.wav"), 0.2, width=1), self.path("o1.c2")], 2),
            ("too long", ["encode", write_wav(self.path("in", "long.wav"), gale_voice.MAX_SECONDS + 1),
                          self.path("o2.c2")], 2),
            ("not a WAV", ["encode", self.write("in/x.wav", "not a wav"), self.path("o3.c2")], 2),
            ("decode text", ["decode", self.write("t.bin", "FAKE TEXT"), self.path("o4.wav")], 2),
            ("decode no frames", ["decode", self.write_bytes("h.c2", HEADER), self.path("o5.wav")], 2),
            ("bad mode", ["send", "--in", write_wav(self.path("in", "ok.wav"), 0.2), "--mode", "600S", "--payload",
                          self.path("o6.bin"), "--out", self.path("o6.wav"), "--gale-tx", self.fake_tx()], 2),
        ]
        for name, args, want in cases:
            r = self.run_voice(*args)
            self.assertEqual(r.returncode, want, f"{name}: {r.stderr}")
            self.assertTrue(r.stderr.startswith("gale-voice: "), name)
            self.assertEqual(r.stdout, "", name)
        self.assertEqual(sorted(n for n in os.listdir(self.d) if n.startswith("o")), [])

    def write_bytes(self, rel, data):
        p = self.path(rel)
        with open(p, "wb") as f:
            f.write(data)
        return p

    def test_missing_coder(self):
        self.no_coders()
        r = self.run_voice("encode", write_wav(self.path("in", "s.wav"), 0.2), self.path("v.c2"))
        self.assertEqual(r.returncode, 1)
        self.assertIn("c2enc not found", r.stderr)
        self.assertFalse(os.path.exists(self.path("v.c2")))
        self.assertFalse(gale_voice.found())

    def test_codec2_root(self):
        root = self.path("root")
        for n, text in (("c2enc", FAKE_C2ENC), ("c2dec", FAKE_C2DEC)):
            p = os.path.join(root, "usr", "bin", n)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w") as f:
                f.write(text.format(exe=sys.executable))
            os.chmod(p, 0o755)
        self.set_env({"GALE_C2ENC": None, "GALE_C2DEC": None, "GALE_CODEC2_ROOT": root})
        path, env = gale_voice.coder("c2dec")
        self.assertEqual(path, os.path.join(root, "usr", "bin", "c2dec"))
        self.assertTrue(env["LD_LIBRARY_PATH"].startswith(os.path.join(root, "usr/lib/x86_64-linux-gnu")))
        self.assertTrue(gale_voice.found())

    def test_send(self):
        self.fake_coders()
        sp = write_wav(self.path("in", "s.wav"), 2.0)
        r = self.run_voice("send", "--in", sp, "--mode", "1200L", "--payload", self.path("q.bin"), "--out",
                           self.path("q.wav"), "--gale-tx", self.fake_tx())
        self.assertEqual(r.returncode, 0, r.stderr)
        s = json.loads(r.stdout)
        self.assertEqual((s["mode"], s["bytes"], s["codec2"]["frames"], s["codec2"]["seconds"]), ("1200L", 307, 50, 2.0))
        with open(self.path("q.wav.argv")) as f:
            argv = json.load(f)
        self.assertEqual(argv[:4], ["--waveform", "110a", "--mode", "1200L"])
        self.assertNotIn("--level-dbfs", argv)  # not given: gale-tx's own default
        # --level-dbfs goes to gale-tx as given.
        r = self.run_voice("send", "--in", sp, "--mode", "1200L", "--payload", self.path("l.bin"), "--out",
                           self.path("l.wav"), "--gale-tx", self.fake_tx(), "--level-dbfs", "-10")
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(self.path("l.wav.argv")) as f:
            argv = json.load(f)
        self.assertEqual(argv[argv.index("--level-dbfs") + 1], "-10")
        # gale-tx refusing (the EOM pattern in the bits) leaves neither file.
        r = self.run_voice("send", "--in", sp, "--mode", "1200S", "--payload", self.path("r.bin"), "--out",
                           self.path("r.wav"), "--gale-tx", self.fake_tx(FAKE_TX_REFUSES))
        self.assertEqual(r.returncode, 2)
        self.assertIn("EOM bit pattern", r.stderr)
        self.assertFalse(os.path.exists(self.path("r.bin")) or os.path.exists(self.path("r.wav")))


class VoiceView(tgt.ScreenBase, FakeCoders):
    """gale-term's Voice view (w): voice heard, played; a WAV sent to the queue."""

    NAME = "20000101T000000Z_1234.5kHz"

    def heard(self, frames=10, name=None):
        n = name or self.NAME
        voice, binary = c2(frames), b"\x00\x01HIDDEN\xfe\xff"
        tgt.modems_capture(self, n, [tgt.verdict("1200S", 2.0, n + ".m110a.1.bin", voice),
                                     tgt.verdict("600S", 9.0, n + ".m110a.2.bin", binary)],
                           payloads=[(n + ".m110a.1.bin", voice), (n + ".m110a.2.bin", binary)])
        return voice

    def test_heard_in_messages_and_voice(self):
        self.no_coders()
        self.heard(frames=50)
        _, out = self.screen(size=(120, 40))
        self.assertIn("+- MESSAGES 2", out)
        self.assertIn("voice Codec2 1200, 2.0 s", out)
        self.assertIn("10 bytes binary", out)
        a, out = self.screen(view="voice")
        lines = out.splitlines()
        self.assertEqual(len(lines), 25)
        self.assertTrue(all(len(l) <= 80 for l in lines), [l for l in lines if len(l) > 80])
        self.assertIn("GALE-TERM  Voice (Codec2, files only, nothing is keyed)", out)
        self.assertIn("Heard (1)  < j/k", out)
        row = next(l for l in lines if "voice Codec2" in l)
        self.assertTrue(row.lstrip().startswith(">"), row)
        self.assertIn("110A 1200S", row)
        self.assertNotIn("HIDDEN", out)
        self.assertNotIn("bytes binary", out)  # only voice is listed here
        self.assertIn("off: Codec2 not found", out)
        # The keys wrap onto the last two rows at 80 columns, q on the second (ed86fd5).
        self.assertIn("Tab list  j/k pick  a play  s stop  1-3 mode  Enter send", lines[-2])
        self.assertIn("q quit", lines[-1])

    def test_legacy_m110a_json_voice(self):
        self.no_coders()
        voice = c2(25)
        cap = "captures/" + self.NAME
        self.write(cap + ".wav", "RIFF")
        self.write(cap + ".json", json.dumps({"utc_start_unix": self.now - 60, "khz": tgt.FAKE_KHZ}))
        self.write(cap + ".m110a.json", json.dumps({"messages": [{"mode": "2400S", "success": 1, "start_s": 1.0,
                                                                  "hex": voice.hex()}]}))
        a, out = self.screen(view="voice")
        self.assertIn("Heard (1)", out)
        self.assertIn("voice Codec2 1200, 1.0 s", out)
        self.assertEqual(a._voice_rx[0]["c2"], voice)

    def test_without_the_module(self):
        self.heard()
        old = gale_term.gale_voice
        gale_term.gale_voice = None
        try:
            _, out = self.screen(size=(120, 40))
            self.assertIn("67 bytes binary", out)  # shown as before: binary
            _, out = self.screen(view="voice")
            self.assertIn("off: gale_voice.py is not installed beside gale_term.py", out)
            self.assertIn("Heard: none yet", out)
        finally:
            gale_term.gale_voice = old

    def test_play_decodes_once(self):
        self.fake_coders()
        voice = self.heard(frames=5)
        a = gale_term.parse_args(["--dir", self.d, "--audio-device", "null"])
        self.assertEqual(a.voice_dir, os.path.join(self.d, "voice"))
        gale_term.key(a, None, ord("w"))
        self.assertEqual(a._view, "voice")
        self.screen(a=a)
        aplay = gale_ctl.aplay_path()
        gale_term.key(a, None, ord("a"))
        out = os.path.join(a.voice_dir, "rx", hashlib.sha256(voice).hexdigest()[:20] + ".wav")
        self.assertTrue(os.path.isfile(out))
        with wave.open(out, "rb") as w:
            self.assertEqual((w.getframerate(), w.getnframes()), (8000, 5 * 320))
        if aplay:
            self.assertIsNotNone(a._player, a._msg)
            self.assertEqual(a._player.wait(timeout=10), 0)
            self.assertTrue(a._msg.startswith("playing voice"), a._msg)
        else:
            self.assertIn("aplay not found", a._msg)
        before = os.stat(out).st_mtime_ns
        gale_term.key(a, None, ord("a"))
        self.assertEqual(os.stat(out).st_mtime_ns, before)  # decoded once
        gale_term.key(a, None, ord("s"))
        self.assertEqual(a._msg, "stopped")
        self.assertIsNone(a._player)
        # Nothing was written beside the captures.
        self.assertEqual(sorted(n for n in os.listdir(self.path("captures")) if n.endswith(".wav")),
                         [self.NAME + ".wav"])

    def test_play_without_codec2(self):
        self.no_coders()
        self.heard()
        a, _ = self.screen(view="voice")
        gale_term.voice_play(a)
        self.assertIn("Codec2 not found", a._msg)
        self.assertIsNone(a._player)
        self.assertFalse(os.path.exists(os.path.join(a.voice_dir, "rx")))

    def finish(self, a):
        end = time.time() + 60
        while a._voice_job and time.time() < end:
            gale_term.voice_poll(a)
            time.sleep(0.05)
        self.assertIsNone(a._voice_job)

    def test_send_from_a_wav(self):
        self.fake_coders()
        write_wav(self.path("voice", "in", "a-first.wav"), 1.0)
        write_wav(self.path("voice", "in", "b-second.wav"), 2.0, freq=300)
        a = gale_term.parse_args(["--dir", self.d, "--gale-tx", self.fake_tx()])
        _, out = self.screen(a=a, view="voice")
        self.assertIn("> a-first.wav", out)
        self.assertIn("1.0 s, 8000 Hz, mono", out)
        self.assertIn("[1] 1200S <", out)
        for k in (9, ord("j"), ord("2")):  # Tab to the WAVs, down to the second, 1200L
            gale_term.voice_key(a, k)
        self.assertEqual((a._voice_focus, os.path.basename(a._vsel_src), a._voice_mode), ("src", "b-second.wav", "1200L"))
        gale_term.voice_key(a, 13)
        self.finish(a)
        self.assertFalse(a._voice_err, a._voice_msg)
        self.assertIn("queued, not keyed: stage 6a", a._voice_msg)
        names = sorted(n for n in os.listdir(a.tx_dir) if not n.endswith(".argv"))
        stem = names[0][:-4]
        self.assertRegex(stem, r"^\d{8}T\d{6}Z-1200L-voice$")
        self.assertEqual(names, [stem + s for s in (".bin", ".json", ".wav")])
        with open(os.path.join(a.tx_dir, stem + ".bin"), "rb") as f:
            self.assertEqual(gale_voice.info(f.read())["frames"], 50)
        with open(os.path.join(a.tx_dir, stem + ".wav.argv")) as f:
            argv = json.load(f)  # 6a run 6: the Voice view asks gale-tx for -10 dBFS peak
        self.assertEqual(argv[argv.index("--level-dbfs") + 1], "-10")
        with open(os.path.join(a.tx_dir, stem + ".json")) as f:
            rec = json.load(f)
        self.assertEqual((rec["mode"], rec["state"], rec["gale_tx"]["codec2"]["seconds"]),
                         ("1200L", "queued, not keyed: stage 6a", 2.0))
        _, out = self.screen(a=a, view="voice")
        self.assertIn("Queued voice (1)", out)
        self.assertIn("110A 1200L queued, not keyed: stage 6a: voice Codec2 1200, 2.0 s", out)
        self.assertIn("Heard: none yet", out)  # our own send is not voice heard
        _, out = self.screen(a=a, size=(160, 40))
        self.assertIn("sent         110A 1200L queued, not keyed: stage 6a: voice Codec2 1200, 2.0 s", out)
        # A queued voice WAV is never played: a in the Voice view plays only voice heard.
        gale_term.voice_key(a, ord("a"))
        self.assertIsNone(a._player)
        self.assertEqual(a._msg, "no voice heard to play")

    def test_send_refusals(self):
        a = gale_term.parse_args(["--dir", self.d, "--gale-tx", self.fake_tx()])
        self.no_coders()
        self.screen(a=a, view="voice")
        gale_term.voice_send_start(a)
        self.assertIn("Codec2 not found", a._voice_msg)
        self.fake_coders()
        self.screen(a=a, view="voice")
        gale_term.voice_send_start(a)
        self.assertEqual(a._voice_msg, f"no WAV to send in {a.voice_in}")
        self.write("voice/in/bad.wav", "not a wav")
        _, out = self.screen(a=a, view="voice")
        self.assertIn("bad.wav", out)
        self.assertIn("not a PCM WAV", out)
        gale_term.voice_send_start(a)
        self.assertEqual(a._voice_msg, "bad.wav: not a PCM WAV")
        self.assertTrue(a._voice_err)
        self.assertFalse(os.path.exists(a.tx_dir))
        # gale-tx refusing the bits: nothing is queued, the reason is shown.
        write_wav(self.path("voice", "in", "good.wav"), 0.5)
        a.gale_tx = self.fake_tx(FAKE_TX_REFUSES)
        self.screen(a=a, view="voice")
        a._vsel_src = self.path("voice", "in", "good.wav")
        gale_term.voice_send_start(a)
        self.finish(a)
        self.assertTrue(a._voice_err)
        self.assertIn("voice not sent", a._voice_msg)
        self.assertIn("EOM bit pattern", a._voice_msg)
        self.assertEqual([n for n in os.listdir(a.tx_dir) if not n.endswith(".argv")], [])

    def test_quit_stops_a_running_send(self):
        self.fake_coders()
        write_wav(self.path("voice", "in", "s.wav"), 0.5)
        slow = self.script("slow-tx", f"#!{sys.executable}\nimport time\ntime.sleep(30)\n")
        a = gale_term.parse_args(["--dir", self.d, "--gale-tx", slow])
        self.screen(a=a, view="voice")
        gale_term.voice_send_start(a)
        self.assertIsNotNone(a._voice_job)
        _, out = self.screen(a=a, view="voice")
        self.assertIn("gale-voice writing", out)
        gale_term.stop_voice(a)
        self.assertIsNone(a._voice_job)
        self.assertEqual(os.listdir(a.tx_dir), [])

    def test_keys_and_view(self):
        self.no_coders()
        for i in range(3):
            self.heard(name=f"2000010{i + 1}T000000Z_1234.5kHz")
        a = gale_term.parse_args(["--dir", self.d])
        for k, v in ((ord("w"), "voice"), (ord("w"), "main"), (ord("w"), "voice"), (27, "main"), (ord("w"), "voice")):
            gale_term.key(a, None, k)
            self.assertEqual(a._view, v)
        _, out = self.screen(a=a)
        self.assertIn("Heard (3)", out)
        first, caps = a._vsel_rx, (a._sel, a._sel_wav)
        gale_term.key(a, None, ord("j"))
        self.assertNotEqual(a._vsel_rx, first)
        self.assertEqual(a._vsel_rx, gale_term.rx_key(a._voice_rx[1]))
        for _ in range(5):
            gale_term.key(a, None, ord("j"))
        self.assertEqual(a._vsel_rx, gale_term.rx_key(a._voice_rx[2]))  # stops at the end
        gale_term.key(a, None, ord("3"))
        self.assertEqual(a._voice_mode, "2400S")
        self.assertEqual((a._sel, a._sel_wav), caps)  # j/k here never moved the capture pick
        r = subprocess.run([sys.executable, "-I", tgt.TOOL, "--dir", self.d, "--once", "--view", "voice"],
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("GALE-TERM  Voice", r.stdout)

    def test_main_key_line_and_help(self):
        _, out = self.screen()
        self.assertIn("w voice", out.splitlines()[-1])
        _, out = self.screen(view="help")
        self.assertIn("w  voice (Codec2)", out)
        _, out = self.screen(view="settings", size=(200, 40))
        self.assertIn("voice           ", out)
        self.assertIn("voice to send   WAVs in " + os.path.join(self.d, "voice", "in"), out)

    def test_voice_dir_is_never_the_captures_dir(self):
        import contextlib
        import io
        err = io.StringIO()
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(err):
            gale_term.parse_args(["--dir", self.d, "--voice-dir", os.path.join(self.d, "captures")])
        self.assertIn("--voice-dir must not be the captures directory", err.getvalue())

    def test_curses(self):
        text = tgt.Curses.run_pty(self, "linux", ["w", "\t", "j", "2"], expect="Codec2 voice over 110A")
        self.assertIn("Heard", text)


def real_chain():
    """Real Codec2 and the modem programs, or None."""
    ok, tx_file, rx = tgt.modem_backends()
    return (tx_file, rx) if ok and gale_voice.found() else None


@unittest.skipUnless(real_chain(), "needs Codec2 (GALE_CODEC2_ROOT or c2enc/c2dec) and m110a_tx_file, m110a_rx")
class VoiceLoopback(tgt.ScreenBase):
    """The M7 Codec2 exit through the screen, no radio: a speech WAV picked in the Voice
    view, sent (Codec2 1200, real gale-tx) to the queue; the queued WAV goes in as a
    capture, tools/modem_verdict.py receives it with m110a_rx; the Voice view lists it as
    heard, a decodes it, and the decoded speech equals a direct decode of the sent bits.
    Speech: tests/make_speech_wav.py (synthetic, this repository's licence)."""

    def test_voice_comes_back(self):
        tx_file, rx = real_chain()
        sp = self.path("voice", "in", "speech.wav")
        r = subprocess.run([sys.executable, "-I", os.path.join(HERE, "make_speech_wav.py"), sp, "--secs", "8",
                            "--speech-from", "0.3", "--speech-to", "7.7", "--snr-db", "40", "--seed", "3"],
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        a = gale_term.parse_args(["--dir", self.d, "--gale-tx", os.path.join(REPO, "tools", "gale_tx.py"),
                                  "--audio-device", "null"])
        old = os.environ.get("GALE_M110A_TX_FILE")
        os.environ["GALE_M110A_TX_FILE"] = tx_file
        try:
            self.screen(a=a, view="voice")
            gale_term.voice_send_start(a)
            end = time.time() + 300
            while a._voice_job and time.time() < end:
                gale_term.voice_poll(a)
                time.sleep(0.1)
        finally:
            if old is None:
                os.environ.pop("GALE_M110A_TX_FILE")
            else:
                os.environ["GALE_M110A_TX_FILE"] = old
        self.assertFalse(a._voice_err, a._voice_msg)
        stem = next(n[:-4] for n in os.listdir(a.tx_dir) if n.endswith(".wav"))
        with open(os.path.join(a.tx_dir, stem + ".bin"), "rb") as f:
            sent = f.read()
        self.assertEqual(gale_voice.info(sent)["frames"], 200)
        name = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(self.now - 120)) + "_1234.5kHz"
        shutil.copy(os.path.join(a.tx_dir, stem + ".wav"), self.path("captures", name + ".wav"))
        self.write(f"captures/{name}.json", json.dumps({"utc_start_unix": self.now - 120, "seconds": 9,
                                                        "trigger": "after-link", "rate": 8000, "khz": tgt.FAKE_KHZ}))
        r = subprocess.run([sys.executable, "-I", os.path.join(REPO, "tools", "modem_verdict.py"), "--m110a", rx,
                            "--m110d", os.path.join(self.d, "no-m110d"), self.path("captures", name + ".wav")],
                           capture_output=True, text=True, timeout=600)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        with open(self.path("captures", name + ".m110a.1.bin"), "rb") as f:
            self.assertEqual(f.read(), sent)  # bit-exact
        _, out = self.screen(a=a, view="voice")
        self.assertIn("Heard (1)", out)
        self.assertIn("110A 1200S", out)
        self.assertIn("voice Codec2 1200, 8.0 s", out)
        gale_term.voice_key(a, ord("a"))
        got = os.path.join(a.voice_dir, "rx", hashlib.sha256(sent).hexdigest()[:20] + ".wav")
        self.assertTrue(os.path.isfile(got), a._msg)
        if a._player:
            a._player.wait(timeout=30)
        direct = self.path("direct.wav")
        gale_voice.decode(sent, direct)
        self.assertEqual(pcm_of(got), pcm_of(direct))
        self.assertEqual(len(pcm_of(got)), 2 * 8 * 8000)


class VoiceService(tgt.ScreenBase, FakeCoders):
    """#18 section 2: a send carries its own service. gale-voice passes --service to gale-tx,
    which tags the burst; gale-term's Voice view writes WAVs of --service and tags what it queues."""
    finish = VoiceView.finish
    run_voice = Cli.run_voice

    def test_cli_passes_the_service_and_the_real_gale_tx_refuses_tx_world(self):
        self.fake_coders()
        sp = write_wav(self.path("in", "s.wav"), 1.0)
        r = self.run_voice("send", "--in", sp, "--mode", "1200S", "--payload", self.path("w.bin"), "--out",
                           self.path("w.wav"), "--gale-tx", self.fake_tx(), "--service", "test-svc")
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(self.path("w.wav.argv")) as f:
            argv = json.load(f)
        self.assertEqual(argv[argv.index("--service") + 1], "test-svc")
        self.assertNotIn("--tx-world", argv)
        r = self.run_voice("send", "--in", sp, "--mode", "1200S", "--payload", self.path("x.bin"), "--out",
                           self.path("x.wav"), "--gale-tx", self.fake_tx(), "--service", "test-svc",
                           "--tx-world", "test-svc")
        self.assertEqual(r.returncode, 2, r.stderr)  # retired
        self.assertFalse(os.path.exists(self.path("x.bin")) or os.path.exists(self.path("x.wav")))

    def test_voice_view_tags_and_refuses(self):
        self.fake_coders()
        write_wav(self.path("voice", "in", "a.wav"), 1.0)
        a = gale_term.parse_args(["--dir", self.d, "--gale-tx", self.fake_tx(), "--service", "no-such"])
        self.screen(a=a, view="voice")
        gale_term.voice_key(a, 13)
        self.assertIsNone(a._voice_job)
        self.assertIn("not written: no table for service `no-such`", a._voice_msg)
        a = gale_term.parse_args(["--dir", self.d, "--gale-tx", self.fake_tx()])
        self.screen(a=a, view="voice")
        gale_term.voice_key(a, 13)
        self.finish(a)
        self.assertFalse(a._voice_err, a._voice_msg)
        stem = [n for n in os.listdir(a.tx_dir) if n.endswith(".json")][0][:-5]
        with open(os.path.join(a.tx_dir, stem + ".wav.argv")) as f:
            argv = json.load(f)
        self.assertEqual(argv[argv.index("--service") + 1], tgt.SVC)
        with open(os.path.join(a.tx_dir, stem + ".json")) as f:
            self.assertEqual(json.load(f)["service"], tgt.SVC)


# ---- the station voice step (tools/voice_leg.py): the source clip, its encoding, the pass ----------------------------
import voice_leg  # noqa: E402
from unittest import mock  # noqa: E402


def speech_wav(path, seconds, rate=16000):
    """A made-up speech-like WAV (a few harmonics, amplitude-modulated) at rate: never anyone's voice."""
    import math
    import struct
    n = int(seconds * rate)
    frames = b"".join(struct.pack("<h", int(6000 * (0.6 + 0.4 * math.sin(2 * math.pi * 3 * i / rate)) *
                                            sum(math.sin(2 * math.pi * f * i / rate) / k
                                                for k, f in enumerate((150, 300, 450, 900), 1)) / 2))
                      for i in range(n))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with wave.open(path, "wb") as w:
        w.setparams((1, 2, rate, 0, "NONE", "not compressed"))
        w.writeframes(frames)
    return path


class VoiceLegClips(unittest.TestCase):
    """The source clip: the newest WAV in the clip folder (or each with --all); none refuses with exit 2."""

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="voice-leg.", dir=os.environ.get("TMPDIR") or None)
        self.addCleanup(shutil.rmtree, self.d, True)

    def touch(self, name, at):
        p = os.path.join(self.d, name)
        with open(p, "wb") as f:
            f.write(b"x")
        os.utime(p, (at, at))
        return p

    def main(self, *argv):
        import io
        from contextlib import redirect_stdout
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = voice_leg.main(list(argv))
        return rc, buf.getvalue()

    def test_none_refuses_with_exit_2_and_names_the_folder(self):
        for folder in (self.d, os.path.join(self.d, "not-there")):
            with self.assertRaises(voice_leg.Refused) as e:
                voice_leg.pick_clips(folder)
            self.assertEqual(str(e.exception), f"no source clip in {folder}")
            rc, out = self.main("--clips", folder)
            self.assertEqual(rc, 2)
            self.assertEqual(out.strip(), f"refused: no source clip in {folder}")

    def test_only_wav_files_count(self):
        self.touch("notes.txt", 100)
        os.makedirs(os.path.join(self.d, "dir.wav"))
        with self.assertRaises(voice_leg.Refused):
            voice_leg.pick_clips(self.d)

    def test_one(self):
        p = self.touch("ident.wav", 100)
        self.assertEqual(voice_leg.pick_clips(self.d), [p])
        self.assertEqual(voice_leg.which_words(1, 1), "the source clip: the newest of 1 WAV file in the clip folder")

    def test_several_newest_first(self):
        old, new, mid = self.touch("a.wav", 100), self.touch("b.WAV", 300), self.touch("c.wav", 200)
        self.assertEqual(voice_leg.pick_clips(self.d), [new])
        self.assertEqual(voice_leg.pick_clips(self.d, every=True), [new, mid, old])
        self.assertEqual(voice_leg.which_words(3, 1), "the source clip: the newest of 3 WAV files in the clip folder")
        self.assertEqual(voice_leg.which_words(3, 3), "the source clips: all 3 WAV files in the clip folder, newest first")

    def test_no_clip_name_is_said(self):
        """The clip is Alex's voice identifying himself: its name is a station value, never printed."""
        self.touch("private-name.wav", 100)
        for n in (1, 2):
            self.assertNotIn("private-name", voice_leg.which_words(n, 1))
        bad = os.path.join(self.d, "private-name.wav")   # not a WAV: refused without its name
        with self.assertRaises(voice_leg.Refused) as e:
            voice_leg.encode_profile(bad, "codec2-700c", self.d)
        self.assertNotIn("private-name", str(e.exception))


class VoiceLegEncode(unittest.TestCase):
    """Each profile encoded at run time from the source WAV, as the kiosk sends it."""

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="voice-leg.", dir=os.environ.get("TMPDIR") or None)
        self.addCleanup(shutil.rmtree, self.d, True)
        self.src = speech_wav(os.path.join(self.d, "src", "s.wav"), 2.0)

    def fake_encode(self, nbytes):
        def enc(speech, out, *_):
            with open(out, "wb") as f:
                f.write(bytes(nbytes))
        return enc

    def test_a_clip_over_one_burst_after_the_trim_is_a_driver_error(self):
        with mock.patch.object(voice_leg.gale_voice, "encode", self.fake_encode(voice_leg.CLIP_MAX + 1)):
            with self.assertRaises(RuntimeError) as e:
                voice_leg.encode_profile(self.src, "codec2-700c", self.d)
        self.assertIn("over one burst", str(e.exception))

    def test_short_or_unreadable_refuses_and_names_no_clip(self):
        short = speech_wav(os.path.join(self.d, "src", "private-short.wav"), 0.9, rate=8000)
        with self.assertRaises(voice_leg.Refused) as e:
            voice_leg.encode_profile(short, "melpe-600", self.d)
        self.assertEqual(str(e.exception), "the source clip is 0.9 s; it must be at least 1 s")
        bad = os.path.join(self.d, "src", "private-bad.wav")
        with open(bad, "wb") as f:
            f.write(b"not a wav")
        with self.assertRaises(voice_leg.Refused) as e:
            voice_leg.encode_profile(bad, "melpe-600", self.d)
        self.assertNotIn("private", str(e.exception))
        speech_wav(os.path.join(self.d, "src", "one.wav"), 1.0, rate=8000)   # 1 s is enough
        voice_leg.source_pcm(os.path.join(self.d, "src", "one.wav"))

    def test_padding_makes_a_clip_new_to_both_stations(self):
        seen = []

        def enc(speech, out, *_):
            with wave.open(speech) as w:
                n = w.getnframes()
            with open(out, "wb") as f:
                f.write(n.to_bytes(4, "little"))
        with mock.patch.object(voice_leg.gale_voice, "encode", enc):
            first, _, _ = voice_leg.encode_profile(self.src, "codec2-700c", self.d)
            held = {voice_leg.decoded_id(first)}

            def is_held(i):
                seen.append(i)
                return i in held
            data, path, pad, used, trimmed = voice_leg.fresh_clip(self.src, "codec2-700c", self.d, is_held)
        self.assertEqual(pad, 1)
        self.assertEqual(int.from_bytes(data, "little"), int.from_bytes(first, "little") + 320)
        self.assertTrue(path.endswith("clip-codec2-700c-1.c2"))
        self.assertEqual(len(seen), 2)
        self.assertEqual((round(used, 3), trimmed), (2.0, False))

    def test_each_profile_limit(self):
        limits = {p: voice_leg.max_seconds(p) for p in voice_leg.ORDER}
        # one burst is the SIS MTU, 2048 bytes (the core: "too long for one burst ... the station controller takes 2048")
        self.assertAlmostEqual(limits["melpe-2400"], 6.5475, places=3)  # 291 frames of 7 bytes, 22.5 ms each
        self.assertAlmostEqual(limits["melpe-1200"], 12.4875, places=3)  # 185 frames of 11 bytes, 67.5 ms each
        self.assertAlmostEqual(limits["melpe-600"], 26.19, places=2)     # 291 frames of 7 bytes, 90 ms each
        self.assertAlmostEqual(limits["codec2-700c"], 20.4, places=2)    # 510 frames of 4 bytes, 40 ms each

    def test_trim_cuts_at_the_quietest_20_ms_before_the_limit_less_margin(self):
        """A long source is cut, as PCM, at the middle of the quietest 20 ms window in the second before the
        profile's limit less 0.5 s; a source within it is sent whole."""
        import struct
        rate = gale_voice.RATE
        n = 10 * rate
        loud = [int(8000 * ((i * 7919) % 97 - 48) / 48) for i in range(n)]
        gap = int(5.6 * rate)                                  # a 30 ms quiet patch at 5.6 s
        for i in range(gap, gap + 240):
            loud[i] = 0
        pcm = struct.pack(f"<{n}h", *loud)
        out, used, trimmed = voice_leg.trim_pcm(pcm, "melpe-2400")   # 6.5475 - 0.5 = 6.0475 s
        self.assertTrue(trimmed)
        cut = len(out) // 2
        self.assertTrue(gap + 80 <= cut <= gap + 160, cut)   # inside the quiet patch, a whole 20 ms window of it
        self.assertLessEqual(used, voice_leg.max_seconds("melpe-2400") - voice_leg.TRIM_MARGIN_S)
        self.assertEqual(out, pcm[:len(out)])
        whole, used, trimmed = voice_leg.trim_pcm(pcm, "melpe-600")   # 10 s fits 26.19 - 0.5
        self.assertEqual((whole, used, trimmed), (pcm, 10.0, False))
        self.assertEqual(voice_leg.used_words("melpe-2400", 5.61, True),
                         "MELPe 2400: 5.6 s of the source clip (trimmed to fit one burst: at most 6.5 s, less 0.5 s)")
        self.assertEqual(voice_leg.used_words("melpe-600", 10.0, False), "MELPe 600: 10.0 s of the source clip")

    @unittest.skipUnless(gale_voice.found(), "needs c2enc and c2dec")
    def test_codec2_700c_real(self):
        """16 kHz in, resampled to 8 kHz; 700C's 4 bytes per 40 ms; the direct decode is 320 samples a frame."""
        clip, _, _ = voice_leg.encode_profile(self.src, "codec2-700c", self.d)
        i = gale_voice.info(clip)
        self.assertEqual(i["codec2"], "700C")
        self.assertEqual(i["frames"], 50)
        self.assertEqual(len(voice_leg.direct_pcm(clip, self.d)), 50 * 320 * 2)
        self.assertEqual(gale_voice.live_profile(clip, "110A", "1200S", ("codec2-700c",))["profile"], "codec2-700c")
        padded, _, _ = voice_leg.encode_profile(self.src, "codec2-700c", self.d, pad_frames=3)
        self.assertEqual(gale_voice.info(padded)["frames"], 53)
        self.assertNotEqual(voice_leg.decoded_id(clip), voice_leg.decoded_id(padded))

    @unittest.skipUnless(os.path.isfile(os.environ.get("GALE_MELPE_STREAM", "")), "needs GALE_MELPE_STREAM")
    def test_a_long_source_is_trimmed_and_fits_each_burst_real(self):
        """A 30 s source, trimmed per profile, encodes within one burst for every profile; the direct decode is of
        the trimmed clip."""
        long = speech_wav(os.path.join(self.d, "src", "long.wav"), 30.0, rate=8000)
        for p in voice_leg.ORDER:
            if p == "codec2-700c" and not gale_voice.found():
                continue
            with self.subTest(profile=p):
                clip, used, trimmed = voice_leg.encode_profile(long, p, self.d)
                self.assertTrue(trimmed)
                self.assertLessEqual(len(clip), voice_leg.CLIP_MAX)
                self.assertLessEqual(used, voice_leg.max_seconds(p) - voice_leg.TRIM_MARGIN_S)
                self.assertGreater(used, voice_leg.max_seconds(p) - voice_leg.TRIM_MARGIN_S - voice_leg.CUT_SEARCH_S)
                pcm = voice_leg.direct_pcm(clip, self.d)
                self.assertAlmostEqual(len(pcm) / 2 / gale_voice.RATE, used, delta=0.1)

    @unittest.skipUnless(os.path.isfile(os.environ.get("GALE_MELPE_STREAM", "")), "needs GALE_MELPE_STREAM")
    def test_melpe_each_rate_real(self):
        for rate in (600, 1200, 2400):
            with self.subTest(rate=rate):
                clip, _, _ = voice_leg.encode_profile(self.src, f"melpe-{rate}", self.d)
                profile, got, samples = gale_voice.melpe_clip(clip)
                self.assertEqual((profile, got), (f"melpe-{rate}", rate))
                self.assertEqual(len(voice_leg.direct_pcm(clip, self.d)), 2 * samples)
                self.assertIsNotNone(gale_voice.live_profile(clip, "110A", voice_leg.PROFILES[profile]["heard"], (profile,)))


class VoiceLegVerdict(unittest.TestCase):
    """The pass: the far speech is the direct decode, and the reception names the profile's burst."""

    PCM = bytes(range(200)) * 4

    def rec(self, mode, profile):
        return {"mode": mode, "voice": {"profile": profile, "boot": "b", "seq": 1, "seconds": 1.0}}

    @staticmethod
    def decode_text(data):
        """core.cpp decode_text, as the far core keeps a modem decode's bytes in its in-box body."""
        out = []
        for c in data:
            out.append("\\\\" if c == 0x5C else "\n" if c == 10 else "\\t" if c == 9 else "\\r" if c == 13
                       else chr(c) if 0x20 <= c < 0x7F else f"\\x{c:02X}")
        return "".join(out)

    def test_undecode_text_gives_back_every_byte(self):
        data = bytes(range(256)) * 2
        self.assertEqual(voice_leg.undecode_text(self.decode_text(data)), data)

    def far_core(self, clip, clip_id, pcm):
        """A far core holding one clip under clip_id: get gives its body and a controller reception of melpe-2400,
        voice_audio its speech whole."""
        import base64

        def ask(req):
            if req.get("id") != clip_id:
                return {"ok": False, "error": "no message with that id"}
            if req["cmd"] == "get":
                return {"ok": True, "messages": [{"id": clip_id, "direction": "in", "body": self.decode_text(clip)}],
                        "reception": dict(self.rec("2400S", "melpe-2400"), report="controller")}
            return {"ok": True, "rate": 8000, "channels": 1, "pcm": base64.b64encode(pcm).decode(),
                    "next_sample": len(pcm) // 2, "done": True}
        return ask

    def test_a_clip_with_a_two_byte_error_passes_by_its_send_and_reports_both_bytes(self):
        """#164: on the air two adjacent bytes of the first block changed. The old leg looked the clip up by the
        hash of the clip sent and never found it; the leg now takes the clip the walk found by its send, reports the
        two bytes, and passes on its decoded speech."""
        sent = bytes([0x4D, 0x45, 0x4C, 0x50, 0x09, 0x60]) + bytes((i * 37) & 0xFF for i in range(1687))
        got = bytearray(sent)
        got[200] ^= 0x41
        got[201] ^= 0x10
        got = bytes(got)
        received = voice_leg.decoded_id(got)
        self.assertNotEqual(received, voice_leg.decoded_id(sent))
        far_pcm = self.PCM[::-1]          # the decoded speech of the clip with the error: not the direct decode
        ask = self.far_core(got, received, far_pcm)
        case = {"profile": "melpe-2400"}
        # the old leg: by the hash of the clip sent, which the far core does not hold
        ok, bad, _ = voice_leg.judge_far(ask, case, sent, self.PCM)
        self.assertFalse(ok)
        self.assertIn("the far core gives no reception for the decoded clip", bad)
        # the new leg: by the id the walk found the clip of the send under
        ok, bad, notes = voice_leg.judge_far(ask, dict(case, received=received), sent, self.PCM)
        self.assertEqual((ok, bad), (True, []))
        self.assertEqual(notes, ["the far clip differs from the clip sent in 2 bytes: offset 200: sent 0x%02X, got "
                                 "0x%02X, offset 201: sent 0x%02X, got 0x%02X" % (sent[200], got[200], sent[201], got[201])])
        # the report: MEASURED for the bytes, PASS on the decode, exit 0
        cases, _ = voice_leg.plan_cases({"gangleri": ["melpe-2400"], "har": ["melpe-2400"]})
        result = {"cases": [{"direction": d, "profile": "melpe-2400", "ok": True, "ready_ms": 9000, "received": received,
                             "steps": []} for d in (0, 1)]}
        lines = []
        rc = voice_leg.report(cases, result, lambda c: voice_leg.judge_far(ask, c, sent, self.PCM), lines.append)
        self.assertEqual(rc, 0, lines)
        self.assertTrue(any(ln.startswith("MEASURED gangleri to har: MELPe 2400: the far clip differs from the clip "
                                          "sent in 2 bytes: offset 200") for ln in lines), lines)
        self.assertTrue(any(ln.startswith(f"PASS gangleri to har: MELPe 2400: the clip arrived as {received}")
                            for ln in lines), lines)

    def test_on_the_air_the_same_bytes_still_need_the_direct_decode_and_no_speech_fails(self):
        clip = bytes(range(60))
        cid = voice_leg.decoded_id(clip)
        ok, bad, notes = voice_leg.judge_far(self.far_core(clip, cid, self.PCM), {"profile": "melpe-2400", "received": cid},
                                             clip, self.PCM)
        self.assertEqual((ok, bad, notes), (True, [], ["the far clip is the clip sent, byte for byte"]))
        ok, bad, _ = voice_leg.judge_far(self.far_core(clip, cid, self.PCM[:-2]), {"profile": "melpe-2400", "received": cid},
                                         clip, self.PCM)
        self.assertFalse(ok)
        self.assertIn("399 samples against 400", bad[0])
        ok, bad, _ = voice_leg.judge_far(self.far_core(clip, cid, b""), {"profile": "melpe-2400", "received": cid},
                                         clip, self.PCM)
        self.assertIn("the far core decoded no speech from the clip it got", bad)

    def test_harris_labels_preserve_live_melpe_classification(self):
        for index, (rate, size, _) in enumerate(gale_voice.MELPE_PROFILES[:2]):
            profile = f"melpe-{rate}"
            clip = gale_voice.MELPE_MAGIC + bytes([index]) + bytes(size)
            with self.subTest(rate=rate):
                self.assertEqual(gale_voice.live_profile(clip, "110A", f"{rate}H", (profile,))["profile"], profile)
                self.assertEqual(gale_voice.live_profile(clip, "110A", f"{rate}S", (profile,))["profile"], profile)
                self.assertIsNone(gale_voice.live_profile(clip, "110A", f"{rate}H", ()))

    def test_pass_for_each_profile(self):
        for profile, heard in (("codec2-700c", "1200S"), ("melpe-600", "600H"), ("melpe-1200", "1200H"),
                               ("melpe-2400", "2400S")):
            self.assertEqual(voice_leg.verdict(profile, self.rec(heard, profile), self.PCM, self.PCM), (True, []))

    def test_wrong_burst_fails(self):
        ok, bad = voice_leg.verdict("melpe-600", self.rec("1200S", "melpe-600"), self.PCM, self.PCM)
        self.assertFalse(ok)
        self.assertEqual(bad, ["heard as 1200S, not 600H"])
        ok, bad = voice_leg.verdict("melpe-1200", {"mode": "1200H"}, self.PCM, self.PCM)
        self.assertEqual(bad, ["the reception names voice profile none, not melpe-1200"])
        ok, bad = voice_leg.verdict("codec2-700c", None, self.PCM, self.PCM)
        self.assertEqual(bad, ["the far core gives no reception for the decoded clip"])

    def test_speech_that_differs_fails_and_says_where(self):
        far = bytearray(self.PCM)
        far[20] ^= 1
        ok, bad = voice_leg.verdict("codec2-700c", self.rec("1200S", "codec2-700c"), bytes(far), self.PCM)
        self.assertFalse(ok)
        self.assertIn("first difference at sample 10", bad[0])
        ok, bad = voice_leg.verdict("codec2-700c", self.rec("1200S", "codec2-700c"), self.PCM[:-2], self.PCM)
        self.assertIn("399 samples against 400", bad[0])
        ok, bad = voice_leg.verdict("codec2-700c", self.rec("1200S", "codec2-700c"), None, self.PCM)
        self.assertEqual(bad, ["the far core gave no speech for the decoded clip"])

    def test_far_speech_reads_every_chunk_and_waits_out_a_busy_decoder(self):
        import base64
        pcm, asked = self.PCM, []

        def ask(req):
            asked.append(req)
            if len(asked) == 1:
                return {"ok": False, "error": "the voice decoder is busy"}
            start = int(req["from_sample"])
            chunk = pcm[2 * start:2 * start + 300]
            nxt = start + len(chunk) // 2
            return {"ok": True, "rate": 8000, "channels": 1, "pcm": base64.b64encode(chunk).decode(),
                    "next_sample": nxt, "done": nxt == len(pcm) // 2}
        self.assertEqual(voice_leg.far_speech(ask, "DEC-x", sleep=lambda s: None), pcm)
        self.assertEqual([r["from_sample"] for r in asked], ["0", "0", "150", "300"])
        self.assertIsNone(voice_leg.far_speech(lambda r: {"ok": False, "error": "no live speech"}, "DEC-x"))

    def test_profiles_and_plan(self):
        reply = {"ok": True, "services": [
            {"service": "mars", "voice_modes": ["melpe-2400", "codec2-700c", "melpe-600"], "payload_modes": ["600S"]},
            {"service": "other", "voice_modes": ["melpe-1200"], "payload_modes": []}]}
        self.assertEqual(voice_leg.profiles_of(reply, "mars"), ["melpe-600", "melpe-2400"],
                         "700C needs 1200S in payload_modes, as COMPOSE offers it")
        self.assertEqual(voice_leg.profiles_of(reply, "nope"), [])
        cases, fails = voice_leg.plan_cases({"gangleri": ["codec2-700c", "melpe-600"], "har": ["melpe-600", "melpe-1200"]})
        self.assertEqual([(c["from"], c["to"], c["profile"]) for c in cases],
                         [("gangleri", "har", "melpe-600"), ("har", "gangleri", "melpe-600")])
        self.assertEqual(fails, ["Codec2 700C: enabled at gangleri, not at har", "MELPe 1200: enabled at har, not at gangleri"])

    def known_leg(self, steps, ok=False, received=None):
        cases, _ = voice_leg.plan_cases({"gangleri": ["melpe-2400"], "har": ["melpe-2400"]})
        back = {"direction": 1, "profile": "melpe-2400", "ok": True, "ready_ms": 9000, "steps": []}
        result = {"cases": [{"direction": 0, "profile": "melpe-2400", "ok": ok, "ready_ms": 9000 if ok else None, "received": received,
                             "steps": steps}, back]}
        lines = []
        rc = voice_leg.report(cases, result, lambda c: (True, []), lines.append)
        return rc, lines

    NODEC = [{"name": "send", "ok": True, "note": "sent"}, {"name": "local", "ok": True},
             {"name": voice_leg.NO_DECODE_STEP, "ok": False,
              "error": "har: zero rows match this send's clip (new DEC- rows: none)"}]

    def test_codec2_miss_before_melpe_delivery(self):
        profiles = ["codec2-700c", "melpe-600"]
        cases, _ = voice_leg.plan_cases({"gangleri": profiles, "har": profiles})
        cases = cases[:2]
        result = {"cases": [dict(cases[0], ok=False, steps=self.NODEC, sent_ms=100000, end_ms=160000),
                            dict(cases[1], ok=True, steps=self.NODEC[:2])]}
        probe = mock.Mock()
        probe.mark.side_effect = [{"key_used": 72, "payloads": {}}, {},
                                  {"key_used": 74, "payloads": {"abcdef012345": "keyed"}}]
        bursts = [{"wall": 125, "burst": 434, "rate": 1200, "bytes": 0, "verdict": "missing-verdict"},
                  {"wall": 190, "burst": 435, "rate": 600, "bytes": 100}]
        probe.window.side_effect = lambda station, start, end: {"bursts": [b for b in bursts if start <= b["wall"] <= end]}
        watch = voice_leg.lq.Watch("gangleri", "har", probe, clock=lambda: 90).begin()
        cases[0]["decoded"] = "DEC-abcdef012345"
        misses = voice_leg.link_misses(cases, result, {0: watch})
        self.assertIn((0, "codec2-700c"), misses)
        self.assertIn("burst 434", misses[0, "codec2-700c"])
        self.assertTrue(voice_leg.spec_code_explained(1, cases, result, misses))

    def test_voice_evidence_is_required_for_every_profile(self):
        payload = "abcdef012345"
        keyed = {payload: "keyed"}
        empty = {"bursts": []}
        cases, _ = voice_leg.plan_cases({st: voice_leg.ORDER for st in voice_leg.PAIR})
        for c in cases:
            c["decoded"] = "DEC-" + payload
            for new, win, start, error in (
                    (keyed, empty, 100000, None),
                    ({"other": "keyed"}, empty, 100000, "keyed this clip"),
                    (keyed, None, 100000, "missing decoder evidence"),
                    (keyed, {"bursts": [{"bytes": 123}]}, 100000, "delivered 1 burst"),
                    (keyed, empty, None, "missing send window")):
                with self.subTest(case=c, error=error):
                    probe = mock.Mock()
                    probe.mark.side_effect = [{"key_used": 72, "payloads": {}}, {},
                                              {"key_used": 76, "payloads": new}]
                    probe.window.return_value = win
                    watch = voice_leg.lq.Watch(c["from"], c["to"], probe).begin()
                    result = {"cases": [dict(c, ok=False, steps=self.NODEC, sent_ms=start, end_ms=160000)]}
                    misses = voice_leg.link_misses([c], result, {c["direction"]: watch})
                    lines = []
                    rc = voice_leg.report([c], result, None, lines.append, misses)
                    self.assertEqual(rc, int(bool(error)), lines)
                    self.assertEqual(voice_leg.spec_code_explained(1, [c], result, misses), not error)
                    if error:
                        self.assertTrue(any(ln.startswith("FAIL") and error in ln for ln in lines), lines)
                    else:
                        self.assertTrue(any(ln.startswith("LINK QUALITY") and payload in ln for ln in lines), lines)

    def test_other_failure_on_known_leg_still_fails(self):
        refused = [{"name": "send", "ok": False, "error": "the core refused the send"}]
        late = self.NODEC[:2] + [{"name": voice_leg.NO_DECODE_STEP, "ok": True}, {"name": "open", "ok": True},
                                 {"name": "play", "ok": False, "error": "no sound"}]
        other = self.NODEC[:2] + [dict(self.NODEC[2], error="har: ambiguous: 2 rows match this send's clip")]
        for steps, received in ((refused, None), (late, "DEC-x"), (other, None)):
            rc, lines = self.known_leg(steps, received=received)
            self.assertEqual(rc, 1, lines)
            self.assertFalse(any(ln.startswith("LINK QUALITY") for ln in lines), lines)

    def test_known_leg_pass_says_it_can_be_closed(self):
        steps = [{"name": "send", "ok": True}]
        rc, lines = self.known_leg(steps, ok=True, received="DEC-x")
        self.assertEqual(rc, 0, lines)
        self.assertTrue(any("#190" in ln and "retested and closed" in ln and ln.startswith("PASS gangleri to har") for ln in lines), lines)

    def test_spec_exit_one_requires_evidence_for_known_no_decode(self):
        cases, _ = voice_leg.plan_cases({"gangleri": ["melpe-2400"], "har": ["melpe-2400"]})
        good = {"direction": 1, "profile": "melpe-2400", "ok": True, "steps": []}
        known = {"direction": 0, "profile": "melpe-2400", "ok": False, "ready_ms": None, "received": None, "steps": self.NODEC}
        other = dict(good, ok=False, steps=[{"name": "send", "ok": False}])
        self.assertFalse(voice_leg.spec_code_explained(1, cases, {"cases": [known, good]}))
        self.assertFalse(voice_leg.spec_code_explained(1, cases, {"cases": [known, other]}))
        self.assertFalse(voice_leg.spec_code_explained(1, cases, {"cases": [good, good]}))
        self.assertFalse(voice_leg.spec_code_explained(1, cases, None))
        self.assertFalse(voice_leg.spec_code_explained(2, cases, {"cases": [known, good]}))
        self.assertFalse(voice_leg.spec_code_explained(None, cases, {"cases": [known, good]}))

    def test_spec_exit_one_is_explained_by_both_known_directions(self):
        profiles = ["melpe-1200", "melpe-2400"]
        cases, _ = voice_leg.plan_cases({"gangleri": profiles, "har": profiles})
        known = {"direction": 0, "profile": "melpe-2400", "ok": False, "received": None, "steps": self.NODEC}
        good = {"direction": 0, "profile": "melpe-1200", "ok": True, "steps": []}
        result = {"cases": [known, dict(known, direction=1), good, dict(good, direction=1)]}
        misses = {(d, "melpe-2400"): "LINK QUALITY" for d in (0, 1)}
        self.assertTrue(voice_leg.spec_code_explained(1, cases, result, misses))
        result["cases"][-1] = dict(known, direction=1, profile="melpe-1200")
        self.assertFalse(voice_leg.spec_code_explained(1, cases, result, misses))

    def test_no_decode_step_name_matches_the_walk(self):
        ts = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "apps", "gale-web", "e2e-roundtrip",
                               "voice.ts"), encoding="utf-8").read()
        self.assertIn(f'"{voice_leg.NO_DECODE_STEP}"', ts)
        self.assertIn(voice_leg.NO_DECODE_ERROR, ts)

    def test_report_lines_and_exit(self):
        cases, _ = voice_leg.plan_cases({"gangleri": ["melpe-600"], "har": ["melpe-600"]})
        step = {"name": "the far station plays it (Play speech)", "ok": True, "note": "the button reads Stop speech while it plays"}
        result = {"cases": [{"direction": 0, "profile": "melpe-600", "ok": True, "ready_ms": 9100, "steps": [step]},
                            {"direction": 1, "profile": "melpe-600", "ok": True, "ready_ms": 9300, "steps": [step]}]}
        lines = []
        self.assertEqual(voice_leg.report(cases, result, lambda c: (True, []), lines.append), 0)
        self.assertIn("MEASURED gangleri to har: MELPe 600: y on the send question to the far core's playback-ready: 9100 ms", lines)
        self.assertTrue(any(ln.startswith("PASS har to gangleri: MELPe 600: the far speech is the direct decode") for ln in lines))
        lines = []
        self.assertEqual(voice_leg.report(cases, result, lambda c: (False, ["heard as 1200S, not 600H"]), lines.append), 1)
        self.assertIn("FAIL gangleri to har: MELPe 600: heard as 1200S, not 600H", lines)
        lines = []
        self.assertEqual(voice_leg.report(cases, {"cases": result["cases"][:1]}, lambda c: (True, []), lines.append), 1)
        self.assertIn("FAIL har to gangleri: MELPe 600: the walk gave no result for it", lines)

    def test_melpe_not_installed_is_read_from_the_library_only(self):
        with mock.patch.dict(os.environ, {"GALE_MELPE_STREAM": os.path.join(tempfile.gettempdir(), "no-such-lib.so")}):
            self.assertEqual(gale_voice.decoder_problem("melpe-600"), voice_leg.MELPE_ABSENT)
        absent = {"ok": True, "voice_decoders": {"codec2-700c": None, "melpe-600": voice_leg.MELPE_ABSENT}}
        there = {"ok": True, "voice_decoders": {"codec2-700c": None, "melpe-600": None}}
        other = {"ok": True, "voice_decoders": {"melpe-600": "unknown voice profile"}}
        self.assertEqual(voice_leg.melpe_missing("/lib.so", {"gangleri": there, "har": there}), [])
        self.assertEqual(voice_leg.melpe_missing("/lib.so", {"gangleri": there, "har": absent}), ["har"])
        self.assertEqual(voice_leg.melpe_missing(None, {"gangleri": there, "har": there}), ["this host"])
        # any other problem, or no status, is not "not installed": the MELPe legs run and fail on it
        self.assertEqual(voice_leg.melpe_missing("/lib.so", {"gangleri": other, "har": {"ok": False}}), [])

    def test_melpe_library_none_only_without_library_and_source(self):
        d = tempfile.mkdtemp(prefix="voice-leg.", dir=os.environ.get("TMPDIR") or None)
        self.addCleanup(shutil.rmtree, d, True)
        with mock.patch.dict(os.environ, {"GALE_MELPE_STREAM": ""}), mock.patch.object(voice_leg, "REPO", d), \
                mock.patch.object(voice_leg, "HERE", d):
            self.assertIsNone(voice_leg.melpe_library(d))
            lib = os.path.join(d, "libgale_melpe_stream.so")
            open(lib, "wb").close()
            os.environ.pop("MARSCOM_PRIVATE_VOICE", None)
            self.assertIsNone(voice_leg.melpe_library(d))
            os.environ["MARSCOM_PRIVATE_VOICE"] = "1"
            self.assertEqual(voice_leg.melpe_library(d), lib)

    def test_walk_skips_melpe_when_a_station_has_no_library(self):
        class IO:
            def __init__(self, decoders):
                self.decoders = decoders

            def api(self, req):
                return {"ok": True, "services": [{"service": "mars", "voice_modes": ["melpe-600"], "payload_modes": []}]}

            def ctl_status(self):
                return {"ok": True, "voice_decoders": self.decoders}
        ios = {"gangleri": IO({"melpe-600": None}), "har": IO({"melpe-600": voice_leg.MELPE_ABSENT})}
        lines = []
        with mock.patch.object(voice_leg, "melpe_library", lambda work, given=None: "/lib.so"), \
                mock.patch.object(voice_leg, "run_spec", side_effect=AssertionError("no walk")):
            rc = voice_leg.walk(["clip.wav"], ios, {}, "mars", "scratch", out=lines.append)
        self.assertEqual(rc, 0)
        self.assertIn("SKIP MELPe 600: MELPe not installed: skipped (no MELPe streaming library on har)", lines)

    def test_step_line(self):
        self.assertEqual([voice_leg.step_line(n) for n in (0, 1, 2, 3)],
                         ["exit 0", "exit 1", "refused (exit 2)", "driver error (exit 3)"])


if __name__ == "__main__":
    unittest.main()
