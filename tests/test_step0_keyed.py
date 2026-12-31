"""The step 0 scripts: tools/step0_keyed.py, the readings of tx_passband.py, ptt_timing.py and drive_level.py, and
the engineering kiosk's bench and PTT line steps, tools/bench_steps.py.

  python3 -I tests/test_step0_keyed.py

No station, no socket, no radio and no sound device: the station is a fake (FakeIO) with a fake core, gale-key and
a fake clock, and audio made here, synthetic, in a scratch directory under the checkout's .t/.
"""
import json
import os
import shutil
import sys
import tempfile
import types
import unittest
import wave
from unittest import mock

import numpy as np
from scipy.signal import butter, sosfilt

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from station_fixture import example_tree  # noqa: E402
EXAMPLE = example_tree()
REPO = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(REPO, "tools"))

import bench_steps  # noqa: E402
import drive_level  # noqa: E402
import ptt_timing  # noqa: E402
import step0_keyed as s0  # noqa: E402
import tx_passband  # noqa: E402

RATE = 8000
T0 = 1796400000.0
LAG = 1.5  # the stairs' fake clock: PTT on at T0 + LAG + 1
TO = "FAKEADDR9"  # an address no output may carry
LP = butter(10, 2700, btype="low", fs=RATE, output="sos")
BAND = butter(6, [550, 3050], btype="band", fs=RATE, output="sos")


def scratch():
    base = os.path.join(REPO, ".t")
    os.makedirs(base, exist_ok=True)
    return tempfile.mkdtemp(prefix="test-step0-", dir=base)


def write_wav(path, x):
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes((np.clip(x, -1, 1) * 32767).astype("<i2").tobytes())


def burst_capture(seed=1, snr_scale=0.3, seconds=12):
    rng = np.random.default_rng(seed)
    x = rng.standard_normal(RATE * seconds) * 0.003
    burst = sosfilt(LP, sosfilt(BAND, rng.standard_normal(RATE * 5))) * snr_scale
    x[3 * RATE:8 * RATE] += burst
    return x


def agc_capture(burst_at=2.0, burst_s=5.0, seconds=60, seed=6):
    """60 s shaped as Gangleri's 600S key of 2026-12-04 at the SDR: the floor, the burst 16 dB over it,
    then the receiver's AGC pulling the floor down 25 dB after key-down and recovering over 13 s."""
    rng = np.random.default_rng(seed)
    n = RATE * seconds
    t = np.arange(n) / RATE
    gain = np.ones(n)
    after = t >= burst_at + burst_s
    gain[after] = 10 ** (-np.clip(25.0 - 25.0 * (t[after] - burst_at - burst_s) / 13.0, 0, 25.0) / 20)
    x = sosfilt(BAND, rng.standard_normal(n)) * 0.01 * gain
    on = (t >= burst_at) & (t < burst_at + burst_s)
    x[on] += sosfilt(LP, sosfilt(BAND, rng.standard_normal(on.sum()))) * 0.06
    return x


def reference(_mode, _scratch):
    return RATE, sosfilt(BAND, np.random.default_rng(9).standard_normal(RATE * 4))


def tone_capture(lift_db=3.0, seconds=10, rf_on=2.0, tone_on=2.08, tone_off=7.08, rf_off=7.2, seed=2):
    rng = np.random.default_rng(seed)
    t = np.arange(RATE * seconds) / RATE
    x = rng.standard_normal(len(t)) * 0.01
    keyed = (t >= rf_on) & (t < rf_off)
    x[keyed] += rng.standard_normal(keyed.sum()) * 0.01 * np.sqrt(10 ** (lift_db / 10) - 1)
    tone = (t >= tone_on) & (t < tone_off)
    x[tone] += 0.2 * np.sin(2 * np.pi * 1000 * t[tone])
    return x


def sweep_recording(seconds=20, f0=100.0, f1=3800.0):
    t = np.arange(int(RATE * (seconds + 1.0))) / RATE
    k = np.log(f1 / f0) / seconds
    st = 0.18
    ph = 2 * np.pi * f0 * (np.exp(k * np.clip(t - st, 0, seconds)) - 1) / k
    sw = np.where((t >= st) & (t <= st + seconds), np.sin(ph), 0) * 0.5
    return sosfilt(LP, sw) + np.random.default_rng(3).standard_normal(len(t)) * 0.005


def gale_key_sweep(f0=300.0, f1=3000.0, seconds=20.0):
    """gale-key's own sweep (make_sweep, 48 kHz), through a 2700 Hz low-pass, at the SDR's 8 kHz."""
    import gale_key
    x48 = gale_key.make_sweep(f0, f1, seconds, -10.0).astype(float) / 32767.0
    y = sosfilt(butter(10, 2700, btype="low", fs=48000, output="sos"), x48)[::6] * 3
    return y + np.random.default_rng(3).standard_normal(len(y)) * 0.002


# The stairs on the fake clock: PTT on at T0 + LAG + 1, the tone 0.25 s later, 13 stairs of 1 s (-30 to -6 dBFS).
STAIRS_PTT_ON = T0 + LAG + 1.0
STAIRS_START = STAIRS_PTT_ON + 0.25
STAIRS_LEVELS = list(range(-30, -5, 2))
STAIRS_PTT_OFF = STAIRS_START + len(STAIRS_LEVELS) + 0.2


def stair_at(t):
    i = int((t - STAIRS_START) // 1.0)
    return STAIRS_LEVELS[i] if 0 <= i < len(STAIRS_LEVELS) and t >= STAIRS_START else None


def received_db(drive, onset):
    """The leakage the SDR hears: the drive less 4 dB, rising at 0.3 dB per dB over the ALC onset."""
    return drive - 4 if drive <= onset else onset - 4 + 0.3 * (drive - onset)


def stairs_capture(onset, seconds=30):
    """Audio from T0 + LAG - 1 of the stairs at the SDR, noise under them."""
    x = np.random.default_rng(5).standard_normal(RATE * seconds) * 0.001
    t = T0 + LAG - 1 + np.arange(len(x)) / RATE
    for i, lv in enumerate(STAIRS_LEVELS):
        on = (t >= STAIRS_START + i) & (t < STAIRS_START + i + 1)
        x[on] += 10 ** (received_db(lv, onset) / 20) * np.sin(2 * np.pi * 1000 * t[on])
    return x


def fake_meter(onset, unkeyed=None, hi_swr_at=None, never_tx=False, always_tx=False):
    """The TX meter on the fake clock: unkeyed F7 reads ff (hi_swr null), keyed reads PO and BD, ALC one bar per
    2 dB over the onset."""
    def m(t):
        keyed = always_tx or (STAIRS_PTT_ON <= t < STAIRS_PTT_OFF and not never_tx)
        if not keyed:
            return dict(unkeyed or {"ok": True, "ptt_tx": False, "hi_swr": None, "po": 15, "alc": None, "pwr": None,
                                    "swr": None, "mod": None, "hex": "ff"})
        lv = stair_at(t)
        alc = 0 if lv is None or lv <= onset else int((lv - onset) // 2)
        swr = hi_swr_at is not None and lv is not None and lv >= hi_swr_at
        return {"ok": True, "ptt_tx": True, "hi_swr": swr, "po": 2, "pwr": 2, "alc": alc, "swr": 0, "mod": 3,
                "hex": "02 2403"}
    return m


# ---- the fake station ---------------------------------------------------------------------------

class FakeSession:
    def __init__(self, io):
        self.io = io

    def prepare(self, step, service):
        self.io.calls.append({"cmd": "step_prepare", "step": step, "service": service})
        return self.io.bench_prepare

    def confirm(self, pid, answer):
        self.io.calls.append({"cmd": "step_confirm", "prepare_id": pid, "answer": answer})
        self.io.keyed_at = self.io.t
        self.io.t += 5.4
        return self.io.bench_reply

    def cancel(self, pid):
        self.io.calls.append({"cmd": "step_cancel", "prepare_id": pid})
        return {"ok": True}

    def close(self):
        pass


GOOD_GK = {"ok": True, "keyed": False, "ptt_port": "held", "emcon": False, "lines": {"rts": False, "dtr": False},
           "interlock": {"dummy_load": {"ok": True, "why": ""}}}


class FakeIO:
    def __init__(self):
        self.t = T0
        self.calls, self.unkeys = [], 0
        self.dummy_ok = True
        self.gk = dict(GOOD_GK)
        self.gk_after_unkey = dict(GOOD_GK)
        self.keyed_at = None
        self.bench_prepare = {"ok": True, "prepare_id": "SP-1",
                              "confirm": {"kind": "bench", "service": "amateur", "channel": "CH1", "tone_hz": 1000,
                                          "tone_s": 5.0, "phrase": "y"}}
        self.bench_reply = {"ok": True, "step": "bench", "exit": 0, "reason": "", "keyed": True, "keyed_s": 5.25,
                            "unkey": "sent"}

    def steps(self):
        return {"ok": True, "steps": {"dummy_load": {"ok": self.dummy_ok}}}

    def bench_session(self):
        return FakeSession(self)

    def gale_key_status(self):
        return self.gk if not self.unkeys else self.gk_after_unkey

    def unkey(self):
        self.unkeys += 1
        return {"ok": True}

    def now(self):
        return self.t

    def sleep(self, s):
        self.t += s

    def cmds(self):
        return [c["cmd"] for c in self.calls]


def facts(**kw):
    f = {"transmitter": {"radio": "ft897d"}, "sdr": {"radio": "rsp2"}, "service": "amateur",
         "payload_modes": ["600S", "75S", "75L", "1200S"], "voice_modes": ["codec2-700c", "melpe-2400"]}
    f.update(kw)
    return lambda: f


class Out(list):
    def __call__(self, line):
        self.append(line)

    def text(self):
        return "\n".join(self)


# ---- station files --------------------------------------------------------------------------------

class StationFiles(unittest.TestCase):
    def setUp(self):
        self.d = scratch()
        os.makedirs(os.path.join(self.d, "services"), mode=0o755)
        with open(os.path.join(REPO, "tests", "fixtures", "services", "amateur.json")) as f:
            self.svc = json.load(f)
        self.svc["keying"]["step0_bench"] = True
        self.svc["radio"].update(payload_modes=["600S"], voice_modes=["melpe-2400"])
        self.write_svc()

    def tearDown(self):
        shutil.rmtree(self.d)

    def write_svc(self):
        with open(os.path.join(self.d, "services", "amateur.json"), "w") as f:
            json.dump(self.svc, f)
        os.chmod(os.path.join(self.d, "services", "amateur.json"), 0o644)

    def test_shipped_service_opts_in_to_keyed_engineering(self):
        with tempfile.TemporaryDirectory() as installed:
            shipped = os.path.join(REPO, "plans", "services")
            for name in os.listdir(shipped):
                if name.endswith(".json"):
                    target = os.path.join(installed, name)
                    shutil.copyfile(os.path.join(shipped, name), target)
                    os.chmod(target, 0o644)
            configured = s0.services.step0_service(installed, os.getuid())
        self.assertTrue(configured["transmit"])
        self.assertTrue(configured["keying"]["step0_bench"])

    def test_gangleri_table_is_worked(self):
        f = s0.station_facts(os.path.join(EXAMPLE, "plans", "radios.json"), os.path.join(self.d, "services"), owner_uid=os.getuid())
        self.assertEqual(f["sdr"]["driver"], "ale-scan")
        self.assertEqual(f["payload_modes"], ["600S"])

    def test_radio_head_is_refused(self):
        with self.assertRaisesRegex(s0.Refused, "radio head"):
            s0.station_facts(os.path.join(EXAMPLE, "plans", "radios-har.json"), os.path.join(self.d, "services"), owner_uid=os.getuid())

    def test_no_sdr_row_is_refused(self):
        with open(os.path.join(EXAMPLE, "plans", "radios.json")) as f:
            t = json.load(f)
        t["radios"] = [r for r in t["radios"] if r["transmit"]]
        p = os.path.join(self.d, "radios.json")
        with open(p, "w") as f:
            json.dump(t, f)
        with self.assertRaisesRegex(s0.Refused, "no receive-only SDR"):
            s0.station_facts(p, os.path.join(self.d, "services"), owner_uid=os.getuid())

    def test_no_sdr_row_is_worked_when_none_is_needed(self):
        with open(os.path.join(EXAMPLE, "plans", "radios.json")) as f:
            t = json.load(f)
        t["radios"] = [r for r in t["radios"] if r["transmit"]]
        p = os.path.join(self.d, "radios.json")
        with open(p, "w") as f:
            json.dump(t, f)
        f = s0.station_facts(p, os.path.join(self.d, "services"), need_sdr=False, owner_uid=os.getuid())
        self.assertIsNone(f["sdr"])
        self.assertEqual(f["transmitter"]["ptt"], "gale-key")

    def test_service_that_does_not_transmit_is_refused(self):
        self.svc["transmit"] = False
        self.write_svc()
        with self.assertRaisesRegex(s0.Refused, "does not transmit"):
            s0.station_facts(os.path.join(EXAMPLE, "plans", "radios.json"), os.path.join(self.d, "services"), owner_uid=os.getuid())

    def test_service_must_match_opt_in(self):
        with self.assertRaisesRegex(s0.Refused, "not the opted-in Step 0 service"):
            s0.station_facts(os.path.join(EXAMPLE, "plans", "radios.json"), os.path.join(self.d, "services"),
                             service="test-svc", owner_uid=os.getuid())

# ---- preconditions ---------------------------------------------------------------------------

class Preconditions(unittest.TestCase):
    def run_pre(self, io):
        out = Out()
        s0.preconditions(io, facts()(), out)
        return out

    def test_all_hold(self):
        out = self.run_pre(FakeIO())
        self.assertEqual(sum(ln.startswith("PASS pre ") for ln in out), 5)

    def test_dummy_load_not_confirmed(self):
        io = FakeIO()
        io.dummy_ok = False
        with self.assertRaisesRegex(s0.Refused, "DUMMY LOAD"):
            self.run_pre(io)

    def test_gale_key_keyed_or_emcon(self):
        for k, v, why in (("keyed", True, "keyed"), ("emcon", True, "EMCON"), ("ptt_port", "lost", "PTT port")):
            io = FakeIO()
            io.gk = dict(GOOD_GK, **{k: v})
            with self.assertRaisesRegex(s0.Refused, why):
                self.run_pre(io)

    def test_interlock_must_hold(self):
        io = FakeIO()
        io.gk = dict(GOOD_GK, interlock={"dummy_load": {"ok": False, "why": "cleared"}})
        with self.assertRaisesRegex(s0.Refused, "interlock"):
            self.run_pre(io)


# ---- tx_passband ----------------------------------------------------------------------------------

class Passband(unittest.TestCase):
    def setUp(self):
        self.d = scratch()
        self.res = os.path.join(self.d, "results")

    def tearDown(self):
        shutil.rmtree(self.d)

    def test_transfer_reads_the_chain(self):
        x = burst_capture()
        a, b, na, nb = tx_passband.burst_bounds(x, RATE)
        r = tx_passband.transfer(x[a:b], x[na:nb], reference(None, None)[1], RATE)
        self.assertAlmostEqual(r["upper_3db_hz"], 2700, delta=40)
        self.assertLess(r["upper_3db_hz"], r["upper_6db_hz"])
        self.assertLess(r["top_transfer_db"], -3)
        self.assertGreater(r["top_sent_db"], -3)

    def test_a_weak_burst_is_no_reading(self):
        x = burst_capture(snr_scale=0.002)
        with self.assertRaises(s0.Failed):
            a, b, na, nb = tx_passband.burst_bounds(x, RATE)
            tx_passband.transfer(x[a:b], x[na:nb], reference(None, None)[1], RATE)

    def test_sweep_reads_the_edges(self):
        sent, level, fit = tx_passband.sweep_levels(sweep_recording(), RATE, 100.0, 3800.0, 20.0)
        rows = {r["level_db"]: r for r in tx_passband.sweep_edges(sent, level)}
        self.assertAlmostEqual(rows[-3]["to_hz"], 2700, delta=25)
        self.assertTrue(rows[-3]["from_is_sweep_start"])
        self.assertAlmostEqual(fit["k"], fit["k_sent"], delta=0.002)

    def test_sweep_command_on_a_file(self):
        p = os.path.join(self.d, "sweep.wav")
        write_wav(p, sweep_recording())
        out = Out()
        self.assertEqual(tx_passband.main(["sweep", p], out=out), 0)
        self.assertIn("-6 dB from", out[-1])
        self.assertIn("MEASURED top-edge loss:", out.text())
        self.assertIn("top-edge loss", out[-1])

    def test_the_sweep_s_top_edge_loss(self):
        sent = np.linspace(300.0, 3000.0, 2701)
        level = np.where(sent < 2600, 0.0, -7.5)
        self.assertEqual(tx_passband.sweep_top_loss(sent, level), (-7.5, 3000.0))
        self.assertEqual(tx_passband.sweep_top_loss(sent[sent < 2500], level[sent < 2500]), (None, None))
        self.assertIn("-7.5 dB (2600-3000 Hz against 1300-2300 Hz)", tx_passband.top_loss_line(-7.5, 3000.0))
        self.assertIn("not read", tx_passband.top_loss_line(None, None))

    def test_gale_keys_sweep_reads_back_through_sweep_levels(self):
        sent, level, fit = tx_passband.sweep_levels(gale_key_sweep(), RATE, 300.0, 3000.0, 20.0)
        self.assertAlmostEqual(fit["k"] / fit["k_sent"], 1.0, delta=0.002)
        rows = {r["level_db"]: r for r in tx_passband.sweep_edges(sent, level)}
        self.assertAlmostEqual(rows[-3]["to_hz"], 2700, delta=40)

    def test_too_little_noise_before_the_burst_is_no_reading(self):
        x = agc_capture(burst_at=0.3)
        with self.assertRaisesRegex(s0.Failed, "noise before the burst"):
            tx_passband.burst_bounds(x[:RATE * 6], RATE)

# ---- ptt_timing -----------------------------------------------------------------------------------

class PttTiming(unittest.TestCase):
    def setUp(self):
        self.d = scratch()
        self.res = os.path.join(self.d, "results")

    def tearDown(self):
        shutil.rmtree(self.d)

    def test_reading(self):
        r = ptt_timing.reading(tone_capture(), RATE)
        self.assertAlmostEqual(r["key_up_lead_ms"], 80, delta=10)
        self.assertAlmostEqual(r["key_down_tail_ms"], 120, delta=10)
        self.assertAlmostEqual(r["rf_lift_db"], 3.0, delta=0.3)

    def test_no_lift_is_no_reading(self):
        with self.assertRaisesRegex(s0.Failed, "RF on and off cannot be read"):
            ptt_timing.reading(tone_capture(lift_db=0.3), RATE)

    def test_analyse_command(self):
        p = os.path.join(self.d, "t.wav")
        write_wav(p, tone_capture())
        out = Out()
        self.assertEqual(ptt_timing.main(["analyse", p], out=out), 0)


# ---- drive_level ----------------------------------------------------------------------------------

class DriveLevel(unittest.TestCase):
    ITEM = {"item_shape": "stairs", "item_tone_hz": 1000.0, "item_from_dbfs": -30.0, "item_to_dbfs": -6.0,
            "item_step_db": 2.0, "item_stair_s": 1.0}

    def test_stairs_item_and_levels(self):
        o = types.SimpleNamespace(tone=1000.0, from_dbfs=-30.0, to_dbfs=-6.0, step=2.0, stair_s=1.0)
        self.assertEqual(drive_level.stairs_item(o), self.ITEM)
        self.assertEqual(s0.stairs_levels(self.ITEM), [float(v) for v in STAIRS_LEVELS])

    def test_the_sdr_reads_the_onset(self):
        stairs, _floor = drive_level.stairs_reading(stairs_capture(-14.0), RATE, T0 + LAG - 1, self.ITEM)
        self.assertEqual(len(stairs), 13)
        self.assertEqual(drive_level.sdr_onset(stairs), -12.0)
        stairs, _floor = drive_level.stairs_reading(stairs_capture(0.0), RATE, T0 + LAG - 1, self.ITEM)
        self.assertIsNone(drive_level.sdr_onset(stairs), "no onset at or below the top stair")

    def test_onset_follows_the_measured_slope(self):
        levels = list(range(-30, -4, 2))
        receive = [20 + 1.10 * (level + 30) for level in levels[:-2]]
        receive.extend([receive[-1] + 0.8] * 2)
        stairs = [dict(level_dbfs=level, rx_db=rx, snr_db=rx) for level, rx in zip(levels, receive)]
        self.assertEqual(drive_level.sdr_onset(stairs), -8)

    def test_an_isolated_bad_stair_refuses_the_reading(self):
        stairs = [dict(level_dbfs=level, rx_db=rx, snr_db=rx) for level, rx in
                  zip(range(-30, -18, 2), (20, 8, 24, 26, 28, 30))]
        with self.assertRaisesRegex(s0.Failed, "out of line with its neighbours"):
            drive_level.sdr_onset(stairs)

    def meter_run(self, **mkw):
        """Meter over the stairs on the fake clock, read at POLL_S as eng_direct's meter_monitor reads it."""
        read = fake_meter(-14.0, **mkw)
        io = types.SimpleNamespace(t=T0, reads=0)

        def tx_meter():
            io.reads += 1
            return read(io.t)
        io.tx_meter, io.now = tx_meter, lambda: io.t
        m = drive_level.Meter(io)
        m.before()
        io.t = STAIRS_PTT_ON
        while io.t < STAIRS_PTT_OFF and not m.why:
            m.tick(io.t)
            io.t += drive_level.POLL_S
        io.t = STAIRS_PTT_OFF + 1
        m.after()
        return m, io

    def test_the_meter_reads_the_onset_beside_the_sdr(self):
        m, _io = self.meter_run()
        self.assertIsNone(m.why)
        stairs, _floor = drive_level.stairs_reading(stairs_capture(-14.0), RATE, T0 + LAG - 1, self.ITEM)
        drive_level.sdr_onset(stairs)
        self.assertEqual(m.per_stair(stairs), -12.0)

    def test_hi_swr_counts_only_while_keyed(self):
        m, _io = self.meter_run(unkeyed={"ok": True, "ptt_tx": False, "hi_swr": True, "po": 15})
        self.assertIsNone(m.why)
        with self.assertRaisesRegex(s0.Failed, "HI SWR"):
            self.meter_run(hi_swr_at=-20.0)

    def test_the_polarity_not_proven_leaves_the_sdr_alone(self):
        m, _io = self.meter_run(never_tx=True)  # F7 never reads transmitting: its bit is not the manual's here
        self.assertIn("did not read transmitting within 3 s", m.why)
        m, io = self.meter_run(always_tx=True)  # F7 reads transmitting before the key
        self.assertIn("reads transmitting before the key", m.why)
        self.assertEqual(io.reads, 1, "no read while keyed once the polarity fails before the key")

    def test_a_meter_that_does_not_answer_is_not_read(self):
        m = drive_level.Meter(types.SimpleNamespace(tx_meter=lambda: {"ok": False, "reason": "no port"}))
        m.before()
        self.assertEqual(m.why, "the TX meter read: no port")

    def test_alc_onset(self):
        self.assertEqual(drive_level.alc_onset([(-30, 0), (-24, 0), (-18, 0), (-12, 2), (-6, 5)]), -12)
        pts = [(-30, 0), (-28, 1.2), (-26, 0.1), (-24, 0), (-22, 1.5), (-20, 3)]
        self.assertEqual(drive_level.alc_onset(pts, 1.0), -28)
        self.assertEqual(drive_level.alc_onset(pts, 1.0, hold=True), -22)
        self.assertIsNone(drive_level.alc_onset([(-30, 0), (-6, 0)]))
        self.assertIsNone(drive_level.alc_onset([(-30, 0)]))

    def test_onset_command(self):
        d = scratch()
        try:
            p = os.path.join(d, "steps.jsonl")
            with open(p, "w") as f:
                for l, a in ((-20, 0), (-14, 0), (-8, 3)):
                    f.write(json.dumps({"level_dbfs": l, "alc": a}) + "\n")
            out = Out()
            self.assertEqual(drive_level.main(["onset", p], out=out), 0)
            self.assertIn("-8 dBFS", out[-1])
        finally:
            shutil.rmtree(d)


# ---- bench_steps: the engineering kiosk's BENCH and PTT LINE steps --------------------------------

class FakePlainSession:
    """The PTT line step's session: the prepare names the step alone; the confirm writes the marker."""

    def __init__(self, io):
        self.io = io

    def prepare_plain(self, step):
        self.io.calls.append({"cmd": "step_prepare", "step": step})
        return self.io.clear_prepare if step == "ptt_line_clear" else self.io.ptt_prepare

    def confirm(self, pid, answer):
        io = self.io
        io.calls.append({"cmd": "step_confirm", "prepare_id": pid, "answer": answer})
        if pid == io.clear_prepare.get("prepare_id"):
            if io.clear_error:
                raise io.clear_error
            if io.clear_reply.get("ok") and io.clear_removes:
                io.rows["ptt_line"] = {"ok": False, "why": "not confirmed", "ptt": None, "written": None}
            return io.clear_reply
        if io.ptt_reply.get("ok"):
            io.rows["ptt_line"] = {"ok": True, "why": "", "ptt": io.rows["ptt"], "written": "x", "attested": "agent"}
        return io.ptt_reply

    def cancel(self, pid):
        self.io.calls.append({"cmd": "step_cancel", "prepare_id": pid})
        return {"ok": True}

    def close(self):
        pass


class BenchIO(FakeIO):
    """FakeIO with the controller's steps rows: the bench key's confirm writes the bench row."""

    def __init__(self):
        super().__init__()
        self.rows = {"ptt": "rts", "dummy_load": {"ok": True},
                     "bench": {"ok": False, "why": "no bench key in the key log", "result": None, "unkey": None,
                               "ptt": None},
                     "ptt_line": {"ok": False, "why": "not confirmed", "ptt": None}}
        self.ptt_prepare = {"ok": True, "prepare_id": "SP-3",
                            "confirm": {"kind": "step", "step": "ptt_line", "phrase": "IT KEYED",
                                        "question": "On the bench key, the radio went to transmit and back."}}
        self.ptt_reply = {"ok": True, "step": "ptt_line", "marker": {"name": "PTT_CONFIRMED", "written": "x"}}
        self.clear_prepare = {"ok": True, "prepare_id": "SP-4",
                              "confirm": {"kind": "step", "step": "ptt_line_clear", "phrase": "CLEAR",
                                          "question": "Clear the PTT line step."}}
        self.clear_reply = {"ok": True, "step": "ptt_line_clear"}
        self.clear_removes, self.clear_error = True, None

    def steps(self):
        self.rows["dummy_load"] = {"ok": self.dummy_ok}
        return {"ok": True, "steps": json.loads(json.dumps(self.rows))}

    def bench_session(self):
        io = self

        class S(FakeSession):
            def confirm(self, pid, answer):
                rep = super().confirm(pid, answer)
                if rep.get("ok") and rep.get("unkey") == "sent":
                    io.rows["bench"] = {"ok": True, "why": "", "result": "keyed", "unkey": "sent", "ptt": "rts",
                                        "keyed_s": rep.get("keyed_s")}
                return rep
        return S(self)

    def step_session(self):
        return FakePlainSession(self)


class BenchSteps(unittest.TestCase):
    def run_bs(self, io, *args, f=None):
        out = Out()
        seen = {}

        def facts_fn(**kw):
            seen.update(kw)
            return (f or facts(sdr=None))()
        rc = bench_steps.main(list(args), io=io, facts_fn=facts_fn, out=out)
        if args[:1] not in (("ptt-line",), ("ptt-line-clear",)):
            self.assertEqual(seen.get("need_sdr"), False)
        self.assertNotIn(TO, out.text())
        return rc, out

    def steps_made(self, io):
        return [(c["cmd"], c.get("step") or c.get("answer")) for c in io.calls if c["cmd"].startswith("step_")]

    def test_both_bench_then_ptt_line_through_the_core(self):
        io = BenchIO()
        rc, out = self.run_bs(io)
        self.assertEqual(rc, 0, out.text())
        self.assertEqual(self.steps_made(io), [("step_prepare", "bench"), ("step_confirm", "y"),
                                               ("step_prepare", "ptt_line"), ("step_confirm", "IT KEYED")])
        self.assertEqual(io.calls[0]["service"], "amateur")
        self.assertNotIn("own SDR", out.text())  # a station with no SDR of its own makes these steps
        self.assertIn("attested agent", out.text())
        self.assertEqual(out[-1], "bench-steps: exit 0: done: bench, PTT line")

    def test_bench_confirms_the_selected_service_only(self):
        def selected():
            return dict(facts(sdr=None)(), service="test-svc")

        io = BenchIO()
        rc, out = self.run_bs(io, "bench", f=selected)
        self.assertEqual(rc, 2, out.text())
        self.assertEqual(self.steps_made(io), [("step_prepare", "bench"), ("step_cancel", None)])

        io = BenchIO()
        io.bench_prepare["confirm"]["service"] = "test-svc"
        rc, out = self.run_bs(io, "bench", f=selected)
        self.assertEqual(rc, 0, out.text())
        self.assertEqual(io.calls[0]["service"], "test-svc")
        self.assertEqual(self.steps_made(io), [("step_prepare", "bench"), ("step_confirm", "y")])

    def test_bench_refused_without_the_dummy_load(self):
        io = BenchIO()
        io.dummy_ok = False
        rc, out = self.run_bs(io, "bench")
        self.assertEqual(rc, 2)
        self.assertEqual(self.steps_made(io), [])

    def test_bench_refused_for_a_radio_head(self):
        def head(**kw):
            raise s0.Refused("the transmitter is not keyed by gale-key (a radio head is keyed by its own unit)")
        out = Out()
        rc = bench_steps.main(["bench"], io=BenchIO(), facts_fn=head, out=out)
        self.assertEqual(rc, 2)
        self.assertIn("radio head", out[-1])

    def test_bench_prepare_with_the_wrong_tone_is_cancelled(self):
        io = BenchIO()
        io.bench_prepare = json.loads(json.dumps(io.bench_prepare))
        io.bench_prepare["confirm"]["tone_s"] = 9.0
        rc, out = self.run_bs(io, "bench")
        self.assertEqual(rc, 2)
        self.assertEqual(self.steps_made(io), [("step_prepare", "bench"), ("step_cancel", None)])

    def test_unclean_bench_key_unkeys_and_stops(self):
        io = BenchIO()
        io.bench_reply = dict(io.bench_reply, ok=False, exit=4)
        rc, out = self.run_bs(io)
        self.assertEqual(rc, 1)
        self.assertEqual(io.unkeys, 1)
        self.assertNotIn(("step_prepare", "ptt_line"), self.steps_made(io))

    def test_ptt_unconfirmed_is_exit_5(self):
        io = BenchIO()
        io.bench_reply = dict(io.bench_reply, ok=False, exit=5)
        rc, out = self.run_bs(io, "bench")
        self.assertEqual(rc, 5)

    def test_ctrl_c_while_bench_still_starts_the_key_sends_the_unkey(self):
        """bench() has no abort yet there: a signal in Confirmer.start() leaves it with no unkey."""
        io = BenchIO()
        with mock.patch.object(bench_steps.walk.Confirmer, "start", side_effect=bench_steps.s0.Interrupted("SIGINT")):
            rc, out = self.run_bs(io)
        self.assertEqual((rc, io.unkeys), (1, 1), out.text())
        self.assertIn("unkey sent", out.text())
        self.assertNotIn(("step_prepare", "ptt_line"), self.steps_made(io))

    def recorded(self):
        io = BenchIO()
        io.rows["ptt_line"] = {"ok": True, "why": "", "ptt": "rts", "written": "x"}
        return io

    def test_ptt_line_clear_takes_the_step_back_and_keys_nothing(self):
        io = self.recorded()
        rc, out = self.run_bs(io, "ptt-line-clear")
        self.assertEqual(rc, 0, out.text())
        self.assertEqual(self.steps_made(io), [("step_prepare", "ptt_line_clear"), ("step_confirm", "CLEAR")])
        self.assertFalse(io.rows["ptt_line"]["ok"])
        self.assertEqual(out[-1], "bench-steps: exit 0: done: PTT line cleared")

    def test_a_ptt_line_clear_that_fails_says_switch_the_radio_off(self):
        for name, fault, code in (
                ("prepare refused", lambda io: io.clear_prepare.update(ok=False, error="training"), 2),
                ("confirm refused", lambda io: io.clear_reply.update(ok=False, error="no approver"), 1),
                ("no answer", lambda io: setattr(io, "clear_error", OSError("gone")), 3),
                ("the step stays", lambda io: setattr(io, "clear_removes", False), 1)):
            with self.subTest(name):
                io = self.recorded()
                fault(io)
                rc, out = self.run_bs(io, "ptt-line-clear")
                self.assertEqual(rc, code, out.text())
                self.assertIn("NOT CLEARED. Switch the radio off. Do not transmit.", out.text())
                if name.endswith("refused"):
                    self.assertIn("training" if name == "prepare refused" else "no approver", out[-1])

    def test_a_prepare_that_is_not_the_ptt_line_clear_is_cancelled(self):
        io = self.recorded()
        io.clear_prepare["confirm"]["step"] = "dummy_load_clear"
        rc, out = self.run_bs(io, "ptt-line-clear")
        self.assertEqual(rc, 2, out.text())
        self.assertEqual(self.steps_made(io), [("step_prepare", "ptt_line_clear"), ("step_cancel", None)])

    def test_ptt_line_refused_with_no_bench_key(self):
        io = BenchIO()
        rc, out = self.run_bs(io, "ptt-line")
        self.assertEqual(rc, 2)
        self.assertEqual(self.steps_made(io), [])
        self.assertIn("the bench step is not done", out[-1])

    def test_ptt_line_refused_when_the_bench_key_was_on_another_line(self):
        io = BenchIO()
        io.rows["bench"] = {"ok": True, "result": "keyed", "unkey": "sent", "ptt": "dtr"}
        rc, out = self.run_bs(io, "ptt-line")
        self.assertEqual(rc, 2)
        self.assertIn("not on the PTT line in use", out[-1])

    def test_ptt_line_prepare_not_its_own_is_cancelled(self):
        io = BenchIO()
        io.rows["bench"] = {"ok": True, "result": "keyed", "unkey": "sent", "ptt": "rts"}
        io.ptt_prepare = json.loads(json.dumps(io.ptt_prepare))
        io.ptt_prepare["confirm"]["phrase"] = "ON AIR"
        rc, out = self.run_bs(io, "ptt-line")
        self.assertEqual(rc, 2)
        self.assertEqual(self.steps_made(io), [("step_prepare", "ptt_line"), ("step_cancel", None)])

    def test_ptt_line_refused_by_the_controller_fails(self):
        io = BenchIO()
        io.rows["bench"] = {"ok": True, "result": "keyed", "unkey": "sent", "ptt": "rts"}
        io.ptt_reply = {"ok": False, "error": "the station controller: the last bench key is over an hour old"}
        rc, out = self.run_bs(io, "ptt-line")
        self.assertEqual(rc, 1)
        self.assertIn("over an hour old", out[-1])

    def test_ptt_line_refused_after_bench_is_a_failure(self):
        io = BenchIO()
        io.ptt_prepare = {"ok": False, "error": "the station controller: no"}
        rc, out = self.run_bs(io)
        self.assertEqual(rc, 1)
        self.assertIn("after bench", out[-1])


if __name__ == "__main__":
    unittest.main()
