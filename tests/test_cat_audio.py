#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""ale-scan --source cat-audio (issue #172, route (b)): the receiver's audio as I with Q = 0, tuned by CAT through
tools/radio_cat.py, and the audio receiver's plan mode (tools/qrg_plan.py and tools/merge_plan.py
--audio-receiver).

  GALE_TEST_BUILD=DIR python3 -I -m unittest discover -s tests -p test_cat_audio.py     (default build/)

  SourceParts  tests/cat_audio_test.cpp: the sideband filter rejects the image of audio fed as I alone and an
               injected lower sideband; CatAudioSource sends one set a tune, blocks for the answer and discards the
               audio before the answer plus the settle.
  Helper       tools/radio_cat.py on SimPCR through a PtyRadio: the ready line, one set confirmed by G000 and
               nothing else sent, G001 and bad requests answered fail, the data file refused on a transmit row.
  Scan         ale-scan --source cat-audio with a fake CAT helper and replayed ALE audio as real input: the words
               of the replayed sounding come out under the channel they were on; one tune a visit; a slow tune is a
               short visit, heard and counted, never an exit; the 141B refusal at start (exit 2), and "not
               measured".
  AudioEnds    issue #177: arecord killed mid-run, arecord failing at once (busy), and arecord gone silent: each
               time ale-scan exits 1 with a line naming the cause, and a tune without audio is no visit.
  Plans        the audio receiver's plans: one channel a window, centre = dial, 48 kHz, Td = 1 / CHPS; 5 ch/s
               refused; without --audio-receiver every plan is byte for byte what the base commit's tools make.

No radio and no sound card. ALE audio is the public wave-owl test vector sound_twas_long.wav (sources/); without
sources/ (the public tree) the replay tests are skipped. Every frequency is a made-up test value, except the public
HFLINK list (plans/amateur) the plan tests read, and no test prints one.
"""
import json
import os
import pathlib
import re
import shutil
import signal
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

import merge_plan  # noqa: E402
import qrg_plan  # noqa: E402
import radio_cat  # noqa: E402
from radio_sims import PtyRadio, SimPCR  # noqa: E402

BUILD = os.environ.get("GALE_TEST_BUILD") or os.path.join(REPO, "build")
ALE_SCAN = os.path.join(BUILD, "ale-scan")
ALE_RX = os.path.join(BUILD, "ale-rx")
CAT_TEST = os.path.join(BUILD, "cat_audio_test")
SCRATCH = os.path.join(REPO, ".t")
VECTOR = os.path.join(REPO, "sources", "external", "wave-owl__ale-core", "vectors", "sound_twas_long.wav")
PCR = os.path.join(REPO, "plans", "radios", "pcr2500.json")
HFLINK = "plans/amateur/hflink-2019-hfn.txt"
AMATEUR = "plans/services/amateur.json"
BASE = "6f946412"  # the commit route (b) was cut from: its plan tools are the reference for SDR plans

D1, D2 = 7_123_000, 10_145_000  # made up: two HF dials
READY = "ready set-only cat_p95_ms=30 after_set_ms=50"

FAKE_HELPER = r'''#!/usr/bin/env python3
# A fake tools/radio_cat.py: "serve --data-file CONFIG --port LOG". CONFIG is JSON: ready (the ready line), delay (s
# before each answer), answer (the answer line). Every request line goes to LOG.
import json, sys, time
a = sys.argv[1:]
cfg = json.load(open(a[a.index("--data-file") + 1]))
log = open(a[a.index("--port") + 1], "a")
print(cfg["ready"], flush=True)
if cfg["ready"].startswith("fail"):
    sys.exit(2)
for line in sys.stdin:
    if line.strip() == "quit":
        break
    log.write(line); log.flush()
    time.sleep(cfg.get("delay", 0))
    print(cfg.get("answer", "ok set-only cat_ms=30"), flush=True)
'''


def scratch(case, prefix):
    os.makedirs(SCRATCH, exist_ok=True)
    d = tempfile.mkdtemp(prefix=prefix, dir=SCRATCH)
    case.addCleanup(shutil.rmtree, d, True)
    return d


def fake_helper(d, ready=READY, delay=0.03, answer=None):
    """(helper path, config path, log path) in d."""
    helper, cfg, log = os.path.join(d, "fake_cat.py"), os.path.join(d, "fake.json"), os.path.join(d, "sets.log")
    pathlib.Path(helper).write_text(FAKE_HELPER)
    os.chmod(helper, 0o700)
    c = {"ready": ready, "delay": delay}
    if answer:
        c["answer"] = answer
    pathlib.Path(cfg).write_text(json.dumps(c))
    pathlib.Path(log).write_text("")
    return helper, cfg, log


def sets(log):
    return pathlib.Path(log).read_text().split("\n")[:-1]


@unittest.skipUnless(os.path.isfile(CAT_TEST), f"no {CAT_TEST}: build it, or set GALE_TEST_BUILD")
class SourceParts(unittest.TestCase):
    def test_the_sideband_filter_rejects_the_image_and_a_lower_sideband(self):
        r = subprocess.run([CAT_TEST, "sideband"], capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(r.stdout.count("ok  "), 18, r.stdout)

    def test_the_visit_clock_keeps_the_td_cadence(self):
        r = subprocess.run([CAT_TEST, "clock"], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(r.stdout.count("ok  "), 9, r.stdout)

    def test_one_set_a_tune_and_the_settle_discarded(self):
        d = scratch(self, "cat-source-")
        helper, cfg, log = fake_helper(d, "ready set-only cat_p95_ms=50 after_set_ms=100")
        r = subprocess.run([CAT_TEST, "source", helper, d], capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("FAIL", r.stdout)


class Helper(unittest.TestCase):
    """tools/radio_cat.py serve on SimPCR through a PtyRadio, as a process."""

    def setUp(self):
        self.d = scratch(self, "radio-cat-")
        self.sim = SimPCR(signal=0x2A)
        self.radio = PtyRadio(self.sim)
        self.addCleanup(self.radio.close)

    def data_file(self, cat=None, after_set=0):
        spec = json.loads(pathlib.Path(PCR).read_text())
        spec["settle_s"].update(cat=cat, after_set=after_set)
        p = os.path.join(self.d, "pcr2500.json")
        pathlib.Path(p).write_text(json.dumps(spec))
        return p

    def serve(self, data_file, requests):
        p = subprocess.run([sys.executable, "-I", os.path.join(REPO, "tools", "radio_cat.py"), "serve", "--data-file",
                            data_file, "--port", self.radio.path], input="".join(r + "\n" for r in requests),
                           capture_output=True, text=True, timeout=60)
        return p.returncode, p.stdout.splitlines()

    def pcr(self):
        return [bytes(f).rstrip(b"\n") for f in self.sim.frames]

    def test_ready_then_one_k0_a_set_confirmed_by_g000_alone(self):
        rc, lines = self.serve(self.data_file(cat=0.035, after_set=0.06), [f"set {D1}", f"set {D2}", "quit"])
        self.assertEqual(rc, 0, lines)
        self.assertEqual(lines[0], "ready set-only cat_p95_ms=35 after_set_ms=60")
        for line in lines[1:]:
            self.assertRegex(line, r"^ok set-only cat_ms=\d+$")
        self.assertEqual(len(lines), 3)
        k0 = [b"K0" + f"{h:010d}".encode() + b"010000" for h in (D1, D2)]
        self.assertEqual(self.pcr(), [b"G300", b"H101", b"G300", b"G0?", b"J4100", k0[0], k0[1]],
                         "a set is one K0 and its G000: nothing else in a visit's budget")
        self.assertEqual(self.sim.freq, D2)
        for v in (str(D1), str(D2), self.radio.path):
            self.assertNotIn(v, "\n".join(lines))

    def test_the_settle_is_not_slept_by_the_helper(self):
        t = time.monotonic()
        rc, lines = self.serve(self.data_file(cat=0.03, after_set=2.0), [f"set {D1}", f"set {D2}"])
        self.assertEqual(rc, 0, lines)
        self.assertLess(time.monotonic() - t, 3.5, "two sets with a 2 s settle: ale-scan discards it, nothing sleeps")

    def test_not_measured_is_said_in_the_ready_line(self):
        rc, lines = self.serve(self.data_file(cat=None), ["quit"])
        self.assertEqual((rc, lines), (0, ["ready set-only not-measured after_set_ms=0"]))

    def test_the_measured_cat_p95_is_said_in_the_ready_line(self):
        rc, lines = self.serve(PCR, ["quit"])
        self.assertEqual((rc, lines), (0, ["ready set-only cat_p95_ms=16 after_set_ms=0"]))

    def test_g001_and_bad_requests_are_answered_fail_and_the_helper_goes_on(self):
        self.sim.fault = "reject"
        rc, lines = self.serve(self.data_file(cat=0.03), [f"set {D1}", "set 1000", "tune 5", "set", f"set {D2}"])
        self.assertEqual(rc, 0, lines)
        self.assertEqual(len(lines), 6)
        self.assertRegex(lines[1], r"^fail .*G001")
        self.assertRegex(lines[2], r"^fail .*HF")
        self.assertEqual(lines[3:5], ["fail the request is set HZ or quit"] * 2)
        self.assertRegex(lines[5], r"^fail .*G001")
        self.assertFalse(any(f.startswith(b"K1") for f in self.sim.frames))

    def test_a_radio_that_does_not_identify_is_refused_exit_2(self):
        self.sim.fault = "reject-identify"
        rc, lines = self.serve(self.data_file(cat=0.03), [f"set {D1}"])
        self.assertEqual(rc, 2)
        self.assertEqual(len(lines), 1)
        self.assertRegex(lines[0], r"^fail .*G001")
        self.assertFalse(any(f.startswith(b"K0") for f in self.sim.frames), "nothing set")

    def test_a_bad_data_file_is_refused_and_named_without_its_path(self):
        p = os.path.join(self.d, "bad.json")
        pathlib.Path(p).write_text("{}")
        rc, lines = self.serve(p, [])
        self.assertEqual(rc, 2)
        self.assertTrue(lines[0].startswith("fail bad.json: must have exactly the fields"), lines)
        self.assertNotIn(self.d, lines[0])

    def test_the_data_file_is_a_receive_only_rows(self):
        import radio_drivers
        spec = json.loads(pathlib.Path(PCR).read_text())
        self.assertEqual(spec["settle_s"]["cat"], 0.016, "the CAT p95 the walk measured on alpha-01")
        for bad in ({"cat": "x"}, {"cat": 6}, {"cat": True}):
            s = dict(spec, settle_s=dict(spec["settle_s"], **bad))
            with self.assertRaisesRegex(radio_drivers.Refused, "settle_s"):
                radio_drivers.parse_radio_file(json.dumps(s), "pcr2500.json")
        s = dict(spec, settle_s={k: v for k, v in spec["settle_s"].items() if k != "cat"})
        with self.assertRaisesRegex(radio_drivers.Refused, "settle_s"):
            radio_drivers.parse_radio_file(json.dumps(s), "pcr2500.json")
        ft = json.loads(pathlib.Path(REPO, "plans", "radios", "ft897d.json").read_text())
        ft["settle_s"]["cat"] = 0.03
        with self.assertRaisesRegex(radio_drivers.Refused, "settle_s"):
            radio_drivers.parse_radio_file(json.dumps(ft), "ft897d.json")

    def test_the_header_states_the_departure(self):
        doc = radio_cat.__doc__
        self.assertIn("ROUTE (b) TEST PATH, A DEPARTURE FROM THE STATION'S DESIGN", doc)
        self.assertIn("only the station controller", doc)
        self.assertIn("second CAT writer", doc)
        cat = pathlib.Path(REPO, "docs", "cat-hamlib.md").read_text()
        self.assertIn("Route (b) test path", cat)


def audio_plan(d, dials, labels, scan_rate=2, extra=""):
    p = os.path.join(d, "audio.plan")
    lines = ["service amateur", "rate 48000", "bw_khz 3", f"dwell {1 / scan_rate:g}", f"scan_rate {scan_rate:g}",
             "receiver audio"]
    lines += [f"window {h} {h}" for h in dials] + [f"chan {h} {lab} amateur" for h, lab in zip(dials, labels)]
    pathlib.Path(p).write_text("\n".join(lines) + "\n" + extra)
    return p


def raw48k(d, wav, lead_s=1.0, tail_s=1.0):
    """The 8 kHz WAV as raw S16LE 48 kHz mono, with silence before and after: the radio's audio on its dial."""
    import numpy as np
    from scipy.signal import resample_poly
    with wave.open(wav) as w:
        x = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").astype(float)
    y = resample_poly(x, 6, 1)
    y = np.concatenate([np.zeros(int(lead_s * 48000)), y, np.zeros(int(tail_s * 48000))])
    p = os.path.join(d, os.path.basename(wav) + ".raw")
    np.clip(np.round(y), -32768, 32767).astype("<i2").tofile(p)
    return p, len(y) / 48000


def noise48k(d, secs=30):
    import numpy as np
    p = os.path.join(d, "noise.raw")
    np.random.default_rng(1).normal(0, 1000, int(secs * 48000)).astype("<i2").tofile(p)
    return p


@unittest.skipUnless(os.path.isfile(ALE_SCAN), f"no {ALE_SCAN}: build it, or set GALE_TEST_BUILD")
class Scan(unittest.TestCase):
    def setUp(self):
        self.d = scratch(self, "cat-scan-")

    def scan(self, plan, helper, cfg, log, secs=None, extra=(), files=(), device="hw:CARD=Test,DEV=0"):
        argv = [ALE_SCAN, "--plan", plan, "--source", "cat-audio", "--data-file", cfg, "--cat-port", log,
                "--cat-helper", helper, "--audio-device", device, "--threads", "2", *extra]
        if not files:  # no sound card here: one dial of noise stands in for the radio's audio
            files = [(D1, noise48k(self.d))]
        for hz, f in files:
            argv += ["--audio-file", f"{hz}={f}"]
        if secs:
            argv += ["--stop-at", f"{time.time() + secs:.3f}"]
        r = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=180, cwd=self.d)
        self.assertGreaterEqual(r.returncode, 0, f"ale-scan died by signal {-r.returncode}: {r.stderr[-800:]}")
        words = [json.loads(ln) for ln in r.stdout.splitlines() if ln.startswith("{")]
        return r, words

    def summary(self, stderr):
        for ln in stderr.splitlines():
            if "cat-audio:" in ln and "short visits of" in ln:
                parts = ln.split("cat-audio: ")[1].split()
                return int(parts[0]), int(parts[4])
        self.fail("no short-visit summary: " + stderr[-600:])

    def reference_words(self):
        r = subprocess.run([ALE_RX, VECTOR], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0)
        return {json.loads(ln)["word"] for ln in r.stdout.splitlines()
                if ln.startswith("{") and not json.loads(ln).get("uncorrectable")}

    def test_help_names_the_source(self):
        r = subprocess.run([ALE_SCAN, "--help"], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0)
        for s in ("--source rsp2|rtlsdr|cat-audio", "--audio-device DEV", "--cat-helper PATH", "second CAT writer",
                  "--cat-p95-ms N", "--settle-ms N", "--scan-squelch DB|off"):
            self.assertIn(s, r.stderr)

    @unittest.skipUnless(os.path.isfile(VECTOR) and os.path.isfile(ALE_RX), "no sources/ vectors or ale-rx")
    def test_replayed_ale_audio_decodes_its_words_under_its_channel(self):
        helper, cfg, log = fake_helper(self.d)
        raw, secs = raw48k(self.d, VECTOR)
        plan = audio_plan(self.d, [D1], ["LBLA"])
        r, words = self.scan(plan, helper, cfg, log, secs=secs + 1.5, files=[(D1, raw)])
        self.assertEqual(r.returncode, 0, r.stderr[-800:])
        ref = self.reference_words()
        self.assertGreaterEqual(len(ref), 5)
        got = {w["word"] for w in words}
        self.assertEqual(got, ref, "every word ale-rx finds in the vector, and no other")
        self.assertTrue(all(round(w["khz"] * 1000) == D1 and w["window"] == 1 and w["service"] == "amateur"
                            for w in words))
        self.assertEqual(set(sets(log)), {f"set {D1}"})
        self.assertEqual(len(sets(log)), self.summary(r.stderr)[1], "one set a visit")

    @unittest.skipUnless(os.path.isfile(VECTOR), "no sources/ vectors")
    def test_two_channels_the_words_only_on_the_one_they_were_on(self):
        helper, cfg, log = fake_helper(self.d)
        raw, secs = raw48k(self.d, VECTOR, lead_s=2.0)
        plan = audio_plan(self.d, [D1, D2], ["LBLA", "LBLB"])
        r, words = self.scan(plan, helper, cfg, log, secs=secs + 2, files=[(D2, raw)])
        self.assertEqual(r.returncode, 0, r.stderr[-800:])
        self.assertGreaterEqual(len(words), 3, r.stderr[-800:])
        self.assertTrue(all(round(w["khz"] * 1000) == D2 and w["window"] == 2 for w in words),
                        "every word under the channel whose audio it was")
        s = sets(log)
        self.assertEqual(s[:4], [f"set {D1}", f"set {D2}", f"set {D1}", f"set {D2}"], "one set a visit, in turn")
        short, visits = self.summary(r.stderr)
        self.assertEqual((len(s), short), (visits, 0))

    def test_a_slow_tune_is_a_short_visit_heard_and_counted_never_an_exit(self):
        helper, cfg, log = fake_helper(self.d, delay=0.2)
        plan = audio_plan(self.d, [D1, D2], ["LBLA", "LBLB"])
        r, _ = self.scan(plan, helper, cfg, log, secs=4)
        self.assertEqual(r.returncode, 0, r.stderr[-800:])
        short, visits = self.summary(r.stderr)
        self.assertGreater(visits, 3)
        self.assertEqual(short, visits, "every tune took 200 ms: 500 - (200 + 50) is under one word")
        self.assertRegex(r.stderr, r"visit 1 short: 2\d\d ms of audio, under one word \(Trw 392 ms\): CAT 2\d\d ms "
                                   r"\+ settle 50 ms in Td 500 ms")
        self.assertEqual(len(sets(log)), visits)
        self.assertNotIn(str(D1), r.stderr)

    def test_the_visit_hears_td_less_cat_and_settle(self):
        helper, cfg, log = fake_helper(self.d, delay=0.03)
        plan = audio_plan(self.d, [D1, D2], ["LBLA", "LBLB"])
        t = time.monotonic()
        r, _ = self.scan(plan, helper, cfg, log, secs=5)
        took = time.monotonic() - t
        self.assertEqual(r.returncode, 0, r.stderr[-800:])
        short, visits = self.summary(r.stderr)
        self.assertEqual(short, 0)
        # Td 500 ms a visit, the switch included: about 2 visits a second (a visit can run past its listen by a
        # block and the decoders' catch-up, never by a whole Td).
        self.assertGreaterEqual(visits, int(took * 2 * 0.6), (visits, took))
        self.assertLessEqual(visits, int(took * 2) + 2, (visits, took))

    def test_refused_at_start_when_cat_and_settle_leave_under_one_word(self):
        helper, cfg, log = fake_helper(self.d, ready="ready set-only cat_p95_ms=100 after_set_ms=50")
        r, _ = self.scan(audio_plan(self.d, [D1, D2], ["A", "B"]), helper, cfg, log)
        self.assertEqual(r.returncode, 2)
        self.assertIn("cat-audio: refused: Td 500 ms - (CAT p95 100 ms + settle 50 ms) = 350 ms of audio, under one "
                      "word (Trw 392 ms)", r.stderr)
        self.assertEqual(sets(log), [], "nothing set")

    def test_refused_at_start_when_not_measured(self):
        helper, cfg, log = fake_helper(self.d, ready="ready set-only not-measured after_set_ms=0")
        r, _ = self.scan(audio_plan(self.d, [D1], ["A"]), helper, cfg, log)
        self.assertEqual(r.returncode, 2)
        self.assertIn("not measured: run the walk", r.stderr)
        self.assertEqual(sets(log), [])

    def test_measured_values_on_the_command_line_override_the_data_file(self):
        helper, cfg, log = fake_helper(self.d, ready="ready set-only not-measured after_set_ms=0")
        plan = audio_plan(self.d, [D1, D2], ["A", "B"])
        r, _ = self.scan(plan, helper, cfg, log, secs=3, extra=("--cat-p95-ms", "30", "--settle-ms", "50"))
        self.assertEqual(r.returncode, 0, r.stderr[-800:])
        self.assertIn("cat-audio: Td 500 ms, CAT p95 30 ms, settle 50 ms: 420 ms of audio a visit", r.stderr)
        self.assertGreater(len(sets(log)), 2)
        helper, cfg, log = fake_helper(self.d, ready=READY)  # the file says 30 and 50; the walk measured more
        r, _ = self.scan(plan, helper, cfg, log, extra=("--cat-p95-ms", "60", "--settle-ms", "60"))
        self.assertEqual(r.returncode, 2)
        self.assertIn("Td 500 ms - (CAT p95 60 ms + settle 60 ms) = 380 ms of audio, under one word", r.stderr)
        self.assertEqual(sets(log), [])
        helper, cfg, log = fake_helper(self.d, ready="ready set-only not-measured after_set_ms=0")
        r, _ = self.scan(plan, helper, cfg, log, extra=("--settle-ms", "50"))
        self.assertEqual(r.returncode, 2)
        self.assertIn("not measured: run the walk", r.stderr, "a settle alone does not make the CAT time measured")
        for bad in ("-1", "5001", "x", ""):
            r = subprocess.run([ALE_SCAN, "--plan", plan, "--source", "cat-audio", "--cat-p95-ms", bad],
                               capture_output=True, text=True, timeout=30)
            self.assertEqual(r.returncode, 2)
            self.assertIn("--cat-p95-ms takes 0..5000 ms", r.stderr)

    def test_a_helper_that_refuses_is_exit_2(self):
        helper, cfg, log = fake_helper(self.d, ready="fail the radio rejected power on (H101) (G001)")
        r, _ = self.scan(audio_plan(self.d, [D1], ["A"]), helper, cfg, log)
        self.assertEqual(r.returncode, 2)
        self.assertIn("the CAT helper refused: the radio rejected power on", r.stderr)

    def test_the_plan_and_the_source_go_together(self):
        helper, cfg, log = fake_helper(self.d)
        sdr = os.path.join(self.d, "sdr.plan")
        pathlib.Path(sdr).write_text(f"service amateur\nrate 2000000\nbw_khz 1600\ndwell 0.5\nwindow 7400000 {D1}\n")
        r, _ = self.scan(sdr, helper, cfg, log)
        self.assertEqual(r.returncode, 2)
        self.assertIn("--source cat-audio needs an audio receiver's plan", r.stderr)
        audio = audio_plan(self.d, [D1], ["A"])
        r = subprocess.run([ALE_SCAN, "--plan", audio], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 2)
        self.assertIn("it is for --source cat-audio", r.stderr)
        bad = os.path.join(self.d, "bad.plan")
        pathlib.Path(bad).write_text(f"service amateur\nrate 48000\nbw_khz 3\ndwell 0.5\nreceiver audio\n"
                                     f"window {D1 + 1500} {D1}\n")
        r, _ = self.scan(bad, helper, cfg, log)
        self.assertEqual(r.returncode, 2)
        self.assertIn("one channel a window, centred on its dial", r.stderr)

    def test_the_options_go_with_their_source(self):
        plan = audio_plan(self.d, [D1], ["A"])
        r = subprocess.run([ALE_SCAN, "--plan", plan, "--cat-port", "x"], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 2)
        self.assertIn("--cat-port is a cat-audio option: give --source cat-audio", r.stderr)
        r = subprocess.run([ALE_SCAN, "--plan", plan, "--source", "cat-audio", "--cat-port", "x"],
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 2)
        self.assertIn("needs --data-file, --cat-port and --audio-device", r.stderr)
        r = subprocess.run([ALE_SCAN, "--plan", plan, "--source", "cat-audio", "--replay", "1=x"],
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 2)
        self.assertIn("--replay is not a cat-audio option", r.stderr)

    def test_scan_squelch_is_a_cat_audio_option_with_a_checked_value(self):
        plan = audio_plan(self.d, [D1], ["A"])
        r = subprocess.run([ALE_SCAN, "--plan", plan, "--scan-squelch", "3"], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 2)
        self.assertIn("--scan-squelch is a cat-audio option: give --source cat-audio", r.stderr)
        for bad in ("-1", "31", "x", ""):
            r = subprocess.run([ALE_SCAN, "--plan", plan, "--source", "cat-audio", "--scan-squelch", bad],
                               capture_output=True, text=True, timeout=30)
            self.assertEqual(r.returncode, 2, bad)
            self.assertIn("--scan-squelch takes 0..30 dB, or off", r.stderr)


FAKE_ARECORD = r'''#!/usr/bin/env python3
# A fake arecord: FAKE_AUDIO (raw S16LE 48 kHz mono, looped) to stdout in --period-time periods, at real-time pace,
# as arecord hands a capture over. ale-scan finds it on PATH. FAKE_PIDFILE, when set: its pid is written there;
# FAKE_STALL_S, when set: after that many seconds it goes on running and sends nothing.
import os, sys, time
if os.environ.get("FAKE_PIDFILE"):
    open(os.environ["FAKE_PIDFILE"], "w").write(str(os.getpid()))
stall = float(os.environ.get("FAKE_STALL_S", "0"))
period_us = 10000
for a in sys.argv[1:]:
    if a.startswith("--period-time="):
        period_us = int(a.split("=")[1])
n = 48000 * period_us // 1000000
blk = open(os.environ["FAKE_AUDIO"], "rb").read()
periods = len(blk) // (n * 2)
t0, k, out = time.monotonic(), 0, sys.stdout.buffer
while True:
    k += 1
    d = t0 + k * period_us / 1e6 - time.monotonic()
    if d > 0:
        time.sleep(d)
    off = (k % periods) * n * 2
    if stall and time.monotonic() - t0 > stall:
        time.sleep(3600)
    try:
        out.write(blk[off:off + n * 2])
        out.flush()
    except BrokenPipeError:
        break
'''

STAMP_HELPER = r'''#!/usr/bin/env python3
# A fake tools/radio_cat.py that writes each set's monotonic time to --port and answers it in 15 ms.
import sys, time
a = sys.argv[1:]
log = open(a[a.index("--port") + 1], "a")
print("ready set-only cat_p95_ms=16 after_set_ms=0", flush=True)
for line in sys.stdin:
    if line.strip() == "quit":
        break
    log.write(f"{time.monotonic():.4f}\n")
    log.flush()
    time.sleep(0.015)
    print("ok set-only cat_ms=15", flush=True)
'''

TRW = 0.392


def receiver_noise(d, secs=30):
    """Noise in a receiver's SSB passband (300-2800 Hz): it trips the stage-1 tone detector now and then, as a
    receiver's audio does on air (issue #176)."""
    import numpy as np
    from scipy.signal import butter, sosfilt
    x = np.random.default_rng(7).normal(0, 1, int(secs * 48000))
    x = sosfilt(butter(6, [300, 2800], "bandpass", fs=48000, output="sos"), x)
    p = os.path.join(d, "receiver_noise.raw")
    np.clip(np.round(x / x.std() * 8000), -32768, 32767).astype("<i2").tofile(p)
    return p


def fsk_bursts(d, secs=20, every_s=1.7, symbols=15):
    """Quiet noise with a burst of random 8-FSK symbols (8 ms each, the ALE tones) every every_s: tones the stage-1
    detector fires on, never a word."""
    import numpy as np
    r = np.random.default_rng(3)
    x = r.normal(0, 300, int(secs * 48000))
    t = np.arange(int(0.008 * 48000)) / 48000
    for start in np.arange(1.0, secs - 1, every_s):
        seg, ph = [], 0.0
        for _ in range(symbols):
            f = 750 + 250 * int(r.integers(8))
            seg.append(8000 * np.sin(ph + 2 * np.pi * f * t))
            ph += 2 * np.pi * f * t[-1]
        seg = np.concatenate(seg)
        k0 = int(start * 48000)
        x[k0:k0 + len(seg)] += seg
    p = os.path.join(d, "bursts.raw")
    np.clip(np.round(x), -32768, 32767).astype("<i2").tofile(p)
    return p


def visit_lengths(stderr):
    """The audio each visit read, s, from -v's lines; and how many were held."""
    out, held = [], 0
    for ln in stderr.splitlines():
        if ln.startswith("ale-scan: window ") and " s" in ln:
            out.append(float(ln.split(") ")[1].split(" s")[0]))
            held += "(held)" in ln
    return out, held


@unittest.skipUnless(os.path.isfile(ALE_SCAN), f"no {ALE_SCAN}: build it, or set GALE_TEST_BUILD")
class Pace(unittest.TestCase):
    """Issue #176: a cat-audio visit lasts Td, the switch included. Live on an IC-PCR2500 the sets went out about
    1.1 s apart at a plan of 2 ch/s: a stage-1 detection on the receiver's noise held each visit --hold-secs (1 s)
    past it. Rule A: a detection without word sync holds at most 2 Trw past it; word sync holds by --hold-secs."""

    def setUp(self):
        self.d = scratch(self, "cat-pace-")

    def test_visits_hold_td_on_a_real_time_capture_and_a_line_a_minute_says_so(self):
        bindir = os.path.join(self.d, "bin")
        os.makedirs(bindir)
        pathlib.Path(bindir, "arecord").write_text(FAKE_ARECORD)
        os.chmod(os.path.join(bindir, "arecord"), 0o700)
        helper = os.path.join(self.d, "stamp_cat.py")
        pathlib.Path(helper).write_text(STAMP_HELPER)
        os.chmod(helper, 0o700)
        log = os.path.join(self.d, "sets.log")
        pathlib.Path(log).write_text("")
        dials = [D1 + 10_000 * i for i in range(9)]
        plan = audio_plan(self.d, dials, [f"L{i}" for i in range(9)])
        env = dict(os.environ, PATH=bindir + os.pathsep + os.environ.get("PATH", ""),
                   FAKE_AUDIO=receiver_noise(self.d))
        r = subprocess.run([ALE_SCAN, "--plan", plan, "--source", "cat-audio", "--data-file", plan, "--cat-port", log,
                            "--cat-helper", helper, "--audio-device", "fake", "--threads", "2",
                            "--stop-at", f"{time.time() + 64:.3f}"],
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=180, cwd=self.d, env=env)
        self.assertEqual(r.returncode, 0, r.stderr[-800:])
        t = [float(x) for x in pathlib.Path(log).read_text().split()]
        gaps = sorted(b - a for a, b in zip(t, t[1:]))
        p50 = gaps[len(gaps) // 2]
        self.assertGreater(len(gaps), 100)
        # Td 500 ms on the visit clock (issue #180): the CAT answer (15 ms), the 10 ms capture period the last audio
        # of a slot arrives in, and the visit's setup sit inside the slot. Before it the interval ran 510 ms.
        self.assertGreaterEqual(p50, 0.495, f"visit interval p50 {p50:.3f} s")
        self.assertLessEqual(p50, 0.505, f"visit interval p50 {p50:.3f} s")
        on_time = sum(abs(g - 0.5) <= 0.005 for g in gaps)
        self.assertGreaterEqual(on_time, 0.8 * len(gaps), f"{on_time} of {len(gaps)} intervals within 5 ms of Td")
        self.assertLessEqual(gaps[-1], 0.5 + 2 * TRW + 0.15, f"visit interval max {gaps[-1]:.3f} s")
        lines = [ln for ln in r.stderr.splitlines() if ln.startswith("ale-scan: cat-audio: last ")]
        self.assertEqual(len(lines), 1, r.stderr[-800:])
        self.assertRegex(lines[0], r"^ale-scan: cat-audio: last 6\d s to \d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z: "
                                   r"\d+ visits, interval p50 (49[5-9]|50[0-5]) ms max \d+ ms "
                                   r"\(Td 500 ms\), \d+ held past their listen by ALE activity, 0 words$")
        visits = int(lines[0].split("Z: ")[1].split()[0])
        held = int(lines[0].split("), ")[1].split()[0])
        self.assertGreater(visits, 100)
        # 120 a minute when nothing holds: each held visit costs at most 2 Trw and the clock's restart.
        self.assertGreaterEqual(visits + 2 * held, 118, lines[0])

    def test_a_detection_without_a_word_holds_at_most_two_trw(self):
        helper, cfg, log = fake_helper(self.d, delay=0.015, ready="ready set-only cat_p95_ms=16 after_set_ms=0")
        plan = audio_plan(self.d, [D1], ["LBLA"])
        argv = [ALE_SCAN, "--plan", plan, "--source", "cat-audio", "--data-file", cfg, "--cat-port", log,
                "--cat-helper", helper, "--audio-device", "fake", "--threads", "2", "-v", "--hold-secs", "3",
                "--audio-file", f"{D1}={fsk_bursts(self.d)}", "--stop-at", f"{time.time() + 15:.3f}"]
        r = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120, cwd=self.d)
        self.assertEqual(r.returncode, 0, r.stderr[-800:])
        lengths, held = visit_lengths(r.stderr)
        self.assertGreaterEqual(held, 3, "a detection still holds the visit: 141B A.5.5.3.2's attempt at word sync")
        # The listen (484 ms), the burst (120 ms: its candidates count as detections) and 2 Trw; --hold-secs 3 held
        # each of these visits past 3 s before rule A.
        self.assertLessEqual(max(lengths), 0.484 + 0.12 + 2 * TRW + 0.06, lengths)

    @unittest.skipUnless(os.path.isfile(VECTOR), "no sources/ vectors")
    def test_word_sync_holds_by_hold_secs(self):
        helper, cfg, log = fake_helper(self.d, delay=0.015, ready="ready set-only cat_p95_ms=16 after_set_ms=0")
        raw, secs = raw48k(self.d, VECTOR)
        plan = audio_plan(self.d, [D1], ["LBLA"])
        argv = [ALE_SCAN, "--plan", plan, "--source", "cat-audio", "--data-file", cfg, "--cat-port", log,
                "--cat-helper", helper, "--audio-device", "fake", "--threads", "2", "-v", "--hold-secs", "3",
                "--audio-file", f"{D1}={raw}", "--stop-at", f"{time.time() + secs + 4:.3f}"]
        r = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=180, cwd=self.d)
        self.assertEqual(r.returncode, 0, r.stderr[-800:])
        lengths, _ = visit_lengths(r.stderr)
        self.assertGreaterEqual(max(lengths), 3.0, "words hold the visit --hold-secs past the last: " + str(lengths))


def colored_noise(d, lo, hi, secs=30, seed=7, rms=3000):
    """Gaussian noise band-limited to lo..hi Hz, raw S16LE 48 kHz. 600-2500 Hz tripped the stage-1 tone detector on
    about half of 484 ms visits, as the receiver's audio did live (issue #176), while openALE's Demodulator left its
    per-tone triple times unset (#172); with them set, it holds almost none."""
    import numpy as np
    from scipy.signal import butter, sosfilt
    x = sosfilt(butter(6, [lo, hi], "bandpass", fs=48000, output="sos"),
                np.random.default_rng(seed).normal(0, 1, int(secs * 48000)))
    p = os.path.join(d, f"noise_{lo}_{hi}_{seed}.raw")
    np.clip(np.round(x / x.std() * rms), -32768, 32767).astype("<i2").tofile(p)
    return p


def vector_in_noise(d, wav, snr_db, lo=600, hi=2500, tail_s=3.0, seed=3):
    """The vector (8 kHz WAV) at snr_db against Gaussian noise band-limited to lo..hi Hz, SNR taken as the vector's
    mean power over its active blocks to the noise power in 3 kHz (noise bandwidth hi - lo scaled to 3 kHz), raw S16LE
    48 kHz, with one second of noise before and tail_s after: one loop of a looped capture. Returns (path, seconds)."""
    import numpy as np
    from scipy.signal import butter, resample_poly, sosfilt
    with wave.open(wav) as w:
        s = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").astype(float)
    blocks = s[:len(s) // 400 * 400].reshape(-1, 400)
    e = np.sqrt((blocks ** 2).mean(1))
    act = s[np.argmax(e > 0.1 * e.max()) * 400:(len(e) - np.argmax(e[::-1] > 0.1 * e.max())) * 400]
    s48 = resample_poly(s, 6, 1)
    n = int((len(s) / 8000 + 1.0 + tail_s) * 48000)
    x = sosfilt(butter(6, [lo, hi], "bandpass", fs=48000, output="sos"), np.random.default_rng(seed).normal(0, 1, n))
    x = x / x.std() * (np.mean(act ** 2) / 10 ** (snr_db / 10) * (hi - lo) / 3000) ** 0.5
    x[48000:48000 + len(s48)] += s48
    p = os.path.join(d, f"vec_{os.path.basename(wav)}_{snr_db}.raw")
    np.clip(np.round(x), -32768, 32767).astype("<i2").tofile(p)
    return p, n / 48000


@unittest.skipUnless(os.path.isfile(ALE_SCAN), f"no {ALE_SCAN}: build it, or set GALE_TEST_BUILD")
class Squelch(unittest.TestCase):
    """The stage-1 detector on receiver noise, and openALE's scan squelch (Demodulator::set_scan_squelch_enabled), off
    by default. Measured on alpha-01's own audio (#172): the noise holds came from the detector's per-tone triple
    times left unset in a new Demodulator, not from the noise's level; with them set, receiver noise holds almost no
    visit with the squelch off, and any margin loses calls that start late in a visit."""

    def setUp(self):
        self.d = scratch(self, "cat-sq-")
        self.bindir = os.path.join(self.d, "bin")
        os.makedirs(self.bindir)
        pathlib.Path(self.bindir, "arecord").write_text(FAKE_ARECORD)
        os.chmod(os.path.join(self.bindir, "arecord"), 0o700)
        self.helper = os.path.join(self.d, "stamp_cat.py")
        pathlib.Path(self.helper).write_text(STAMP_HELPER)
        os.chmod(self.helper, 0o700)

    def scan(self, plan, raw, secs, extra=(), helper_log=None):
        bindir, helper = self.bindir, self.helper
        log = helper_log
        pathlib.Path(log).write_text("")
        env = dict(os.environ, PATH=bindir + os.pathsep + os.environ.get("PATH", ""), FAKE_AUDIO=raw)
        r = subprocess.run([ALE_SCAN, "--plan", plan, "--source", "cat-audio", "--data-file", plan, "--cat-port", log,
                            "--cat-helper", helper, "--audio-device", "fake", "--threads", "2", "-v",
                            "--stop-at", f"{time.time() + secs:.3f}", *extra],
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=secs + 60, cwd=self.d,
                           env=env)
        self.assertEqual(r.returncode, 0, r.stderr[-800:])
        return r

    def test_receiver_noise_holds_almost_no_visit_with_the_default(self):
        # This noise held about half the visits while a new Demodulator read its triple times from stale memory.
        plan = audio_plan(self.d, [D1], ["LBLA"])
        raw = colored_noise(self.d, 600, 2500)
        r = self.scan(plan, raw, 24, (), os.path.join(self.d, "on.log"))
        lengths, held = visit_lengths(r.stderr)
        self.assertGreaterEqual(len(lengths), 30, "the scan ran")
        self.assertLessEqual(held, 2, f"held {held} of {len(lengths)}")

    @unittest.skipUnless(os.path.isfile(VECTOR), "no sources/ vectors")
    def test_a_call_in_receiver_noise_is_heard_with_the_default(self):
        # Three channels, the same capture on each, looped: a call in receiver noise at 0 dB and at -3 dB SNR in 3 kHz.
        plan = audio_plan(self.d, [D1, D1 + 10_000, D1 + 20_000], ["A", "B", "C"])
        for snr in (0, -3):
            raw, _ = vector_in_noise(self.d, VECTOR, snr)
            r = self.scan(plan, raw, 30, (), os.path.join(self.d, f"on{snr}.log"))
            words = [json.loads(ln)["word"] for ln in r.stdout.splitlines() if ln.startswith("{")]
            self.assertGreaterEqual(len(set(words)), 4, f"{snr} dB: the call is heard: {sorted(set(words))}")


# arecord as alpha-01 met it on 2026-12-08 (issue #177): the sound card held by another process.
BUSY_ARECORD = """#!/bin/sh
echo "arecord: main:850: audio open error: Device or resource busy" >&2
exit 1
"""


@unittest.skipUnless(os.path.isfile(ALE_SCAN), f"no {ALE_SCAN}: build it, or set GALE_TEST_BUILD")
class AudioEnds(unittest.TestCase):
    """Issue #177: when arecord died, ale-scan kept tuning with no audio, about 5000 "visits" of 12 ms a minute, and
    never exited, so run.sh never started it again. The audio ending now ends ale-scan, exit 1, with its cause."""

    def setUp(self):
        self.d = scratch(self, "cat-ends-")
        self.bin = os.path.join(self.d, "bin")
        os.makedirs(self.bin)
        self.helper = os.path.join(self.d, "stamp_cat.py")
        pathlib.Path(self.helper).write_text(STAMP_HELPER)
        os.chmod(self.helper, 0o700)
        self.log = os.path.join(self.d, "sets.log")
        pathlib.Path(self.log).write_text("")
        self.plan = audio_plan(self.d, [D1, D2], ["LBLA", "LBLB"])

    def arecord(self, body):
        pathlib.Path(self.bin, "arecord").write_text(body)
        os.chmod(os.path.join(self.bin, "arecord"), 0o700)

    def start(self, **env):
        argv = [ALE_SCAN, "--plan", self.plan, "--source", "cat-audio", "--data-file", self.plan, "--cat-port",
                self.log, "--cat-helper", self.helper, "--audio-device", "fake", "--threads", "2",
                "--stop-at", f"{time.time() + 60:.3f}"]
        env = dict(os.environ, PATH=self.bin + os.pathsep + os.environ.get("PATH", ""),
                   FAKE_AUDIO=noise48k(self.d), **env)
        return subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, cwd=self.d, env=env, start_new_session=True)

    @staticmethod
    def end(p):
        """ale-scan and its children gone: a fake arecord left behind would hold stderr open."""
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        if p.poll() is None or p.stdout and not p.stdout.closed:
            try:
                p.communicate(timeout=10)
            except (subprocess.TimeoutExpired, ValueError):
                pass

    def sets(self):
        return [float(x) for x in pathlib.Path(self.log).read_text().split()]

    def error_line(self, stderr, cause):
        """Alex, 2026-12-08, "it should have failed loudly": one line, ERROR, its UTC time, the cause."""
        found = [ln for ln in stderr.splitlines() if ln.startswith("ERROR ")]
        self.assertEqual(len(found), 1, stderr[-800:])
        self.assertRegex(found[0], r"^ERROR \d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z ale-scan: cat-audio: the audio "
                                   r"stopped: " + re.escape(cause) + r"; exiting 1 to be started again$")

    def visits(self, stderr):
        for ln in stderr.splitlines():
            if "short visits of" in ln:
                return int(ln.split("short visits of ")[1].split()[0])
        self.fail("no visit summary: " + stderr[-600:])

    def test_arecord_killed_mid_run_ends_ale_scan_exit_1_with_the_cause(self):
        self.arecord(FAKE_ARECORD)
        pidfile = os.path.join(self.d, "arecord.pid")
        p = self.start(FAKE_PIDFILE=pidfile)
        try:
            end = time.monotonic() + 20
            while time.monotonic() < end and len(self.sets()) < 6:
                time.sleep(0.05)
            self.assertGreaterEqual(len(self.sets()), 6, "the scan did not get going")
            killed = time.monotonic()
            os.kill(int(pathlib.Path(pidfile).read_text()), signal.SIGKILL)
            _, err = p.communicate(timeout=30)
        finally:
            self.end(p)
        took = time.monotonic() - killed
        self.assertEqual(p.returncode, 1, err[-800:])
        self.error_line(err, "arecord was killed by signal 9")
        self.assertLess(took, 10, "ale-scan ends within its close of the CAT helper, not minutes later")
        after = [t for t in self.sets() if t > killed]
        self.assertLessEqual(len(after), 1, "at most the tune in progress when the audio ended; no 12 ms visits")
        n = len(self.sets())
        self.assertIn(self.visits(err), (n - 1, n), "a tune that got no audio is not counted as a visit")
        self.assertNotIn(str(D1), err)

    def test_arecord_busy_at_once_ends_ale_scan_exit_1_and_counts_no_visit(self):
        self.arecord(BUSY_ARECORD)
        p = self.start()
        try:
            _, err = p.communicate(timeout=30)
        finally:
            self.end(p)
        self.assertEqual(p.returncode, 1, err[-800:])
        self.assertIn("arecord: main:850: audio open error: Device or resource busy", err, "arecord's own words")
        self.error_line(err, "arecord exited 1 (its own message, if any, is above)")
        self.assertLessEqual(len(self.sets()), 1, "one tune at most: the first, which started arecord")
        self.assertEqual(self.visits(err), 0, "no audio, no visit")
        self.assertNotIn(" visits, interval", err)

    def test_arecord_gone_silent_ends_ale_scan_after_the_stall_bound(self):
        self.arecord(FAKE_ARECORD)
        pidfile = os.path.join(self.d, "arecord.pid")
        p = self.start(FAKE_STALL_S="2", FAKE_PIDFILE=pidfile)
        try:
            _, err = p.communicate(timeout=40)
        finally:
            self.end(p)
        self.assertEqual(p.returncode, 1, err[-800:])
        self.error_line(err, "no audio for 3 s: the capture has stopped")
        pid = int(pathlib.Path(pidfile).read_text())
        self.assertFalse(os.path.exists(f"/proc/{pid}") and pathlib.Path(f"/proc/{pid}/stat").read_text().split()[2]
                         != "Z", "ale-scan ended the silent arecord before it exited")
        n = len(self.sets())
        self.assertIn(self.visits(err), (n - 1, n))


def run_tool(argv, cwd=REPO):
    return subprocess.run([sys.executable, "-I", *argv], capture_output=True, text=True, timeout=60, cwd=cwd)


class Plans(unittest.TestCase):
    def setUp(self):
        self.d = scratch(self, "audio-plan-")

    def plan_lines(self, path):
        return [ln for ln in pathlib.Path(path).read_text().splitlines() if ln and not ln.startswith("#")]

    def assert_audio(self, lines, td=0.5):
        self.assertIn("rate 48000", lines)
        self.assertIn("bw_khz 3", lines)
        self.assertIn(f"dwell {td:g}", lines)
        self.assertIn("receiver audio", lines)
        self.assertFalse(any(ln.startswith("wwv") for ln in lines))
        wins = [ln.split()[1:] for ln in lines if ln.startswith("window")]
        self.assertTrue(wins)
        self.assertTrue(all(len(w) == 2 and w[0] == w[1] for w in wins), "one channel a window, centre = dial")
        return wins

    def test_qrg_plan_audio_receiver(self):
        out = os.path.join(self.d, "hfn-audio")
        r = run_tool(["tools/qrg_plan.py", "--hflink", HFLINK, "--service-table", AMATEUR, "--scan-rate", "2",
                      "--audio-receiver", "-o", out])
        self.assertEqual(r.returncode, 0, r.stderr)
        lines = self.plan_lines(out)
        wins = self.assert_audio(lines)
        self.assertIn("scan_rate 2", lines)
        sdr = self.plan_lines(os.path.join(REPO, "plans", "amateur", "hfn-rtlsdr"))
        chans = sorted(ln for ln in sdr if ln.startswith("chan"))
        self.assertEqual(sorted(ln for ln in lines if ln.startswith("chan")), chans, "the same channels and labels")
        self.assertEqual(len(wins), len(chans))

    def test_five_channels_a_second_cannot_hold_a_word(self):
        r = run_tool(["tools/qrg_plan.py", "--hflink", HFLINK, "--service-table", AMATEUR, "--scan-rate", "5",
                      "--audio-receiver", "-o", os.path.join(self.d, "p")])
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("5 channels per second gives Td 200 ms, under one word (Trw 392 ms)", r.stderr)
        with self.assertRaises(ValueError):
            qrg_plan.audio_dwell(5)
        self.assertEqual(qrg_plan.audio_dwell(2), 0.5)

    def test_the_sdr_options_do_not_go_with_an_audio_receiver(self):
        for extra in (["--rate", "2000000"], ["--bw-khz", "1600"], ["--wwv-khz", "auto"]):
            r = run_tool(["tools/qrg_plan.py", "--hflink", HFLINK, "--service-table", AMATEUR, "--audio-receiver",
                          *extra])
            self.assertNotEqual(r.returncode, 0, extra)
            self.assertIn("--audio-receiver takes no --rate, --bw-khz or --wwv-khz", r.stderr)

    def base_tools(self):
        """The base commit's qrg_plan.py and merge_plan.py, in a scratch dir of their own."""
        tools = os.path.join(self.d, "base-tools")
        os.mkdir(tools)
        for t in ("qrg_plan.py", "merge_plan.py", "services.py"):
            blob = subprocess.run(["git", "show", f"{BASE}:tools/{t}"], cwd=REPO, capture_output=True, check=True).stdout
            pathlib.Path(tools, t).write_bytes(blob)
        return tools

    def test_sdr_plans_are_what_the_base_makes(self):
        try:
            tools = self.base_tools()
        except subprocess.CalledProcessError:
            self.skipTest(f"no commit {BASE} in this checkout")
        # Both planners need the same table. The base loader predates newer payload modes.
        table = pathlib.Path(self.d, "amateur.json")
        table.write_bytes(subprocess.check_output(["git", "show", f"{BASE}:{AMATEUR}"], cwd=REPO))
        for args in (["--scan-rate", "2", "--rate", "2000000", "--bw-khz", "1600"], [], ["--auto-only"],
                     ["--wwv-khz", "auto", "--dwell", "1.5"]):
            outs = []
            for t in (os.path.join(tools, "qrg_plan.py"), os.path.join(REPO, "tools", "qrg_plan.py")):
                o = os.path.join(self.d, f"q{len(outs)}")
                r = run_tool([t, "--hflink", HFLINK, "--service-table", str(table), *args, "-o", o])
                self.assertEqual(r.returncode, 0, r.stderr)
                outs.append(pathlib.Path(o).read_text().replace(t, "TOOL"))
            self.assertEqual(outs[0], outs[1], args)
        a = os.path.join(REPO, "plans", "amateur", "hfn-rtlsdr")
        b = os.path.join(self.d, "other")
        pathlib.Path(b).write_text("service other\nrate 2000000\nbw_khz 1600\ndwell 0.5\nscan_rate 2\n"
                                   f"window 7400000 {D1}\nchan {D1} X other\n")
        outs = []
        for t in (os.path.join(tools, "merge_plan.py"), os.path.join(REPO, "tools", "merge_plan.py")):
            o = os.path.join(self.d, f"m{len(outs)}")
            r = run_tool([t, "--plan", "amateur", a, "--plan", "other", b, "--trimmable", "amateur", "-o", o])
            self.assertEqual(r.returncode, 0, r.stderr)
            outs.append(pathlib.Path(o).read_bytes())
        self.assertEqual(outs[0], outs[1])

    def test_merge_audio_plans(self):
        a = audio_plan(self.d, [D1, D2], ["A", "B"])
        b = os.path.join(self.d, "b")
        pathlib.Path(b).write_text("service other\nrate 48000\nbw_khz 3\ndwell 0.5\nscan_rate 2\nreceiver audio\n"
                                   f"window {D1 + 3000} {D1 + 3000}\nchan {D1 + 3000} C other\n")
        lines, summary = merge_plan.merge([merge_plan.read_plan(a, "amateur"), merge_plan.read_plan(b, "other")])
        wins = self.assert_audio(lines)
        self.assertEqual(len(wins), 3)
        self.assertIn("3 channels in 3 windows", summary)
        sdr = os.path.join(REPO, "plans", "amateur", "hfn-rtlsdr")
        with self.assertRaisesRegex(merge_plan.PlanError, "merges only with audio receivers' plans"):
            merge_plan.merge([merge_plan.read_plan(sdr, "amateur"), merge_plan.read_plan(b, "other")])

    def test_merge_makes_an_audio_plan_of_the_station_s_plan(self):
        sdr = os.path.join(REPO, "plans", "amateur", "hfn-rtlsdr")
        lines, _ = merge_plan.merge([merge_plan.read_plan(sdr, "amateur")], audio_receiver=True)
        wins = self.assert_audio(lines)
        self.assertEqual(len(wins), len([ln for ln in self.plan_lines(sdr) if ln.startswith("chan")]))
        self.assertIn("scan_rate 2", lines)
        five = os.path.join(self.d, "five")
        pathlib.Path(five).write_text(pathlib.Path(sdr).read_text().replace("scan_rate 2", "scan_rate 5"))
        with self.assertRaisesRegex(merge_plan.PlanError, "under one word"):
            merge_plan.merge([merge_plan.read_plan(five, "amateur")], audio_receiver=True)

    def test_scan_services_leg_carries_the_receiver_line_into_its_test_plan(self):
        # The leg's test plan takes the station plan's receiver lines; without "receiver audio" it would not merge
        # with an audio station's plans (merge_plan above).
        src = pathlib.Path(REPO, "tools", "test_service.py").read_text()
        self.assertIn('["scan_rate"], ["receiver"])', src)
        a = audio_plan(self.d, [D1], ["A"])
        t = os.path.join(self.d, "t")
        pathlib.Path(t).write_text("service test\nrate 48000\nbw_khz 3\ndwell 0.5\nscan_rate 2\nreceiver audio\n"
                                   f"window 7400000 {D2} {D2 + 3000}\n")
        lines, _ = merge_plan.merge([merge_plan.read_plan(a, "amateur"), merge_plan.read_plan(t, "test")])
        self.assert_audio(lines)

    @unittest.skipUnless(os.path.isfile(ALE_SCAN), f"no {ALE_SCAN}")
    def test_ale_scan_takes_the_plan_qrg_plan_makes(self):
        out = os.path.join(self.d, "hfn-audio")
        r = run_tool(["tools/qrg_plan.py", "--hflink", HFLINK, "--service-table", AMATEUR, "--scan-rate", "2",
                      "--audio-receiver", "-o", out])
        self.assertEqual(r.returncode, 0, r.stderr)
        helper, cfg, log = fake_helper(self.d, ready="ready set-only not-measured after_set_ms=0")
        r = subprocess.run([ALE_SCAN, "--plan", out, "--source", "cat-audio", "--data-file", cfg, "--cat-port", log,
                            "--cat-helper", helper, "--audio-device", "hw:CARD=Test,DEV=0"],
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 2)
        self.assertIn("channels in", r.stderr, "the plan loaded and its channels built")
        self.assertIn("not measured: run the walk", r.stderr)


if __name__ == "__main__":
    unittest.main()
