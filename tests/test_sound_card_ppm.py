#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""tools/sound_card_ppm.py: the card's rate error from a receive stream's packets.

  python3 -I tests/test_sound_card_ppm.py [-v]

Synthetic packets only: a made-up card running a known ppm off nominal, arriving with random delay,
with sender overruns (marker bit, timestamp jump), a sender restart (new SSRC), duplicates and a
lost packet. The station files are fakes in a scratch directory (a made-up multicast group), and the
stream is never joined: check() gets a fake listener. One test joins nothing either: it reads the
kernel's receive time from a UDP datagram on 127.0.0.1. No group, port or station value may reach
the row's text. Scratch goes to a new directory under TMPDIR and is left there.
"""
import io
import contextlib
import os
import random
import socket
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "tools"))
import sound_card_ppm as scp  # noqa: E402

WORK = tempfile.mkdtemp(prefix="test_sound_card_ppm.")
GROUP, PORT = "239.255.77.41", 5010   # made up


def stream(ppm, seconds, seed=1, t0=1_800_000_000.0, ssrc=0x1234, ts0=4_000_000_000, seq0=65000,
           xrun_at=None, xrun_frames=4800, jitter_s=0.004):
    """Packets as listen() gives them: (arrival, ssrc, seq, ts, marker, samples), 480 samples each.
    The card counts RATE*(1+ppm/1e6) samples per host second. An overrun at packet xrun_at loses
    xrun_frames, and the sender's estimate of the loss is 7 frames off (the host clock's estimate)."""
    rnd = random.Random(seed)
    rate = scp.RATE * (1 + ppm / 1e6)
    out, frames, gap = [], 0, 0
    n = int(seconds * scp.RATE / 480)
    for i in range(n):
        marker = False
        if xrun_at is not None and i == xrun_at:
            frames += xrun_frames
            gap += xrun_frames + 7
            marker = True
        frames += 480
        t_sample = t0 + frames / rate
        arrival = t_sample + 0.002 + rnd.expovariate(1 / jitter_s)
        ts = (ts0 + 480 * i + gap) & 0xFFFFFFFF  # rtp_send: the frames it read, plus its estimate of the lost
        out.append((arrival, ssrc, (seq0 + i) & 0xFFFF, ts, marker, 480))
    return out


def write_conf(d, text):
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "gale-rx.conf"), "w") as f:
        f.write(text)
    return d


class Measure(unittest.TestCase):
    def test_fast_card(self):
        m = scp.measure(stream(+37.0, 600))
        self.assertAlmostEqual(m["ppm"], 37.0, delta=0.5)
        self.assertLess(m["se_ppm"], 0.5)
        self.assertEqual(m["runs"], 1)

    def test_slow_card(self):
        m = scp.measure(stream(-12.5, 600, seed=3))
        self.assertAlmostEqual(m["ppm"], -12.5, delta=0.5)

    def test_nominal_card(self):
        m = scp.measure(stream(0.0, 400, seed=4))
        self.assertAlmostEqual(m["ppm"], 0.0, delta=0.5)

    def test_overrun_splits_the_run(self):
        pk = stream(+50.0, 600, seed=5, xrun_at=30000)
        self.assertEqual(len(scp.runs(pk)), 2)
        self.assertAlmostEqual(scp.measure(pk)["ppm"], 50.0, delta=0.5)

    def test_new_sender_splits_the_run(self):
        a = stream(+20.0, 300, seed=6)
        b = stream(+20.0, 300, seed=7, t0=a[-1][0] + 1.0, ssrc=0x9999, ts0=17, seq0=3)
        self.assertEqual(len(scp.runs(a + b)), 2)
        self.assertAlmostEqual(scp.measure(a + b)["ppm"], 20.0, delta=0.6)

    def test_lost_and_duplicate_packets_do_not_break_it(self):
        pk = stream(+8.0, 400, seed=8)
        pk = pk[:1000] + pk[1001:] + [pk[2000]]
        self.assertEqual(len(scp.runs(pk)), 1)
        self.assertAlmostEqual(scp.measure(pk)["ppm"], 8.0, delta=0.5)

    def test_timestamp_wraps(self):
        pk = stream(+15.0, 300, seed=9, ts0=0xFFFFFFFF - 48000 * 100)
        self.assertEqual(len(scp.runs(pk)), 1)
        self.assertAlmostEqual(scp.measure(pk)["ppm"], 15.0, delta=0.7)

    def test_too_short_is_no_measurement(self):
        m = scp.measure(stream(+5.0, 60))
        self.assertNotIn("ppm", m)
        self.assertIn("fewer than", m["why"])

    def test_nothing_heard(self):
        self.assertNotIn("ppm", scp.measure([]))

    def test_the_result_carries_the_clean_block_count(self):
        """The count held against MIN_BLOCKS goes with every result: 600 s is 60 clean 10 s blocks, 60 s is 6."""
        m = scp.measure(stream(+37.0, 600))
        self.assertEqual(m["clean_blocks"], 60)
        self.assertLessEqual(m["blocks"], m["clean_blocks"])
        m = scp.measure(stream(+5.0, 60))
        self.assertEqual(m["clean_blocks"], m["blocks"])
        self.assertIn(f"{m['clean_blocks']} clean 10 s blocks", m["why"])
        self.assertEqual(scp.measure([])["clean_blocks"], 0)


class Check(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(dir=WORK)
        self.heard = []

    def hear(self, ppm=+22.0, seconds=600):
        def f(group, port, iface, secs):
            self.heard.append((group, port, iface, secs))
            return stream(ppm, seconds, seed=11)
        return f

    def private(self, text):
        return write_conf(os.path.join(self.d, "rx-sched"), text)

    def no_rtp_env(self):
        return f"draws-rtp-env = {os.path.join(self.d, 'none.env')}\n"

    def test_stream_from_audio_source(self):
        p = self.private(f"audio-source = rtp:{GROUP}:{PORT}:lo\n" + self.no_rtp_env())
        row = scp.check(p, 600, synced=True, hear=self.hear())
        self.assertEqual(row["status"], "PASS", row)
        self.assertEqual(self.heard, [(GROUP, PORT, "lo", 600)])
        self.assertAlmostEqual(row["ppm"], 22.0, delta=0.5)
        self.assertGreaterEqual(row["clean_blocks"], scp.MIN_BLOCKS, "the row carries the clean block count")
        self.assertNotIn(GROUP, row["why"])
        self.assertNotIn(str(PORT), row["why"])

    def test_stream_from_the_radio_heads_file(self):
        env = os.path.join(self.d, "rtp.env")
        with open(env, "w") as f:
            f.write(f"# made up\nRTP_DEST={GROUP}\nRTP_PORT={PORT}\nRTP_IFACE=eno1\n")
        p = self.private(f"audio-card = Loop\ndraws-rtp-env = {env}\n")
        row = scp.check(p, 600, synced=True, hear=self.hear(-3.0))
        self.assertEqual(row["status"], "PASS", row)
        self.assertEqual(self.heard[0][:3], (GROUP, PORT, "eno1"))

    def test_unit_env_wins(self):
        p = self.private(f"audio-source = rtp:{GROUP}:{PORT}\n" + self.no_rtp_env())
        self.assertEqual(scp.stream_of(p, env={"audio-card": "X", "not-a-key": "y"})[:2], (GROUP, PORT))

    def test_card_recorded_directly_is_not_opened(self):
        p = self.private("audio-card = CODEC\n" + self.no_rtp_env())
        row = scp.check(p, 600, synced=True, hear=self.hear())
        self.assertEqual(row["status"], "NOT MEASURED")
        self.assertIn("not opened", row["why"])
        self.assertEqual(self.heard, [])

    def test_unicast_is_never_joined(self):
        p = self.private("audio-source = rtp:10.1.2.3:5008\n" + self.no_rtp_env())
        row = scp.check(p, 600, synced=True, hear=self.hear())
        self.assertEqual(row["status"], "NOT MEASURED")
        self.assertEqual(self.heard, [])
        self.assertNotIn("10.1.2.3", row["why"])

    def test_unsynchronized_clock_fails(self):
        p = self.private(f"audio-source = rtp:{GROUP}:{PORT}\n" + self.no_rtp_env())
        row = scp.check(p, 600, synced=False, hear=self.hear())
        self.assertEqual(row["status"], "FAIL")
        self.assertIn("synchronized", row["why"])
        self.assertEqual(self.heard, [])

    def test_max_ppm(self):
        p = self.private(f"audio-source = rtp:{GROUP}:{PORT}\n" + self.no_rtp_env())
        self.assertEqual(scp.check(p, 600, max_ppm=30, synced=True, hear=self.hear(22.0))["status"], "PASS")
        row = scp.check(p, 600, max_ppm=10, synced=True, hear=self.hear(22.0))
        self.assertEqual(row["status"], "FAIL")
        self.assertIn("over 10", row["why"])

    def test_short_listen_fails(self):
        p = self.private(f"audio-source = rtp:{GROUP}:{PORT}\n" + self.no_rtp_env())
        row = scp.check(p, 60, synced=True, hear=lambda *a: stream(1.0, 60))
        self.assertEqual(row["status"], "FAIL")
        self.assertIn("no measurement", row["why"])

    def test_join_error_is_not_measured(self):
        p = self.private(f"audio-source = rtp:{GROUP}:{PORT}\n" + self.no_rtp_env())

        def boom(*a):
            raise OSError(19, "No such device")
        row = scp.check(p, 600, synced=True, hear=boom)
        self.assertEqual(row["status"], "NOT MEASURED")


class FakeSession:
    def __init__(self, ok=True):
        self.ok = ok

    def marker_ok(self):
        return self.ok


class OwnSenderCheck(unittest.TestCase):
    """--own-sender: under the take-over the station's sender is stopped; the session sends the card's stream itself
    for the window. A fake sender here: no card is opened and nothing is sent."""

    def setUp(self):
        self.d = tempfile.mkdtemp(dir=WORK)
        self.events = []
        test = self

        class Sender:
            def __init__(self, argv):
                test.events.append(("argv", argv))
                self.error = ""
                self.exit = None

            def start(self):
                test.events.append(("start",))
                test.sender = self
                return self

            def ended(self):
                return self.exit

            def stop(self):
                test.events.append(("stop",))
        self.Sender = Sender

    def private(self, text):
        return write_conf(os.path.join(self.d, "rx-sched"), text + f"draws-rtp-env = {os.path.join(self.d, 'no.env')}\n")

    def hear(self, ppm=+5.0, end_early=None):
        def f(group, port, iface, secs):
            self.events.append(("hear", group, port, iface, secs))
            if end_early is not None:
                self.sender.exit = end_early
                self.sender.error = "Device or resource busy"
            return stream(ppm, secs, seed=3)
        return f

    def test_the_card_is_sent_for_the_window_then_stopped(self):
        p = self.private(f"audio-source = rtp:{GROUP}:{PORT}:lo\naudio-card = CARDX\n")
        row = scp.check(p, 600, synced=True, hear=self.hear(), own_sender=True, sender=self.Sender,
                        session=FakeSession())
        self.assertEqual(row["status"], "PASS", row)
        self.assertAlmostEqual(row["ppm"], 5.0, delta=0.5)
        self.assertEqual(row["sender"], "own")
        self.assertEqual([e[0] for e in self.events], ["argv", "start", "hear", "stop"])
        argv = self.events[0][1]
        self.assertEqual(argv[2], os.path.join(ROOT, "tools", "rtp_send.py"))
        self.assertEqual(argv[3:], ["--card", "CARDX", "--group", GROUP, "--port", str(PORT), "--ttl", "0",
                                    "--iface", "lo"])
        self.assertEqual(self.events[2][1:], (GROUP, PORT, "lo", 600))
        for v in (GROUP, str(PORT), "CARDX"):
            self.assertNotIn(v, row["why"])

    def test_the_unit_env_card_wins(self):
        p = self.private(f"audio-source = rtp:{GROUP}:{PORT}\naudio-card = CARDX\n")
        scp.check(p, 600, synced=True, hear=self.hear(), own_sender=True, sender=self.Sender, session=FakeSession(),
                  env={"audio-card": "CARDY"})
        self.assertIn("CARDY", self.events[0][1])
        self.assertNotIn("--iface", self.events[0][1])

    def test_refused_outside_the_take_over(self):
        p = self.private(f"audio-source = rtp:{GROUP}:{PORT}\naudio-card = CARDX\n")
        for session in (FakeSession(ok=False), None):
            with self.subTest(session=session):
                env_keep = {k: os.environ.pop(k) for k in list(os.environ) if k.startswith("GREYBEARD_ENG_")}
                try:
                    row = scp.check(p, 600, synced=True, hear=self.hear(), own_sender=True, sender=self.Sender,
                                    session=session)
                finally:
                    os.environ.update(env_keep)
                self.assertEqual(row["status"], "NOT MEASURED")
                self.assertIn("only inside the engineering take-over", row["why"])
                self.assertEqual(self.events, [])

    def test_refused_where_the_stream_comes_from_the_radio_head(self):
        env = os.path.join(self.d, "rtp.env")
        with open(env, "w") as f:
            f.write(f"RTP_DEST={GROUP}\nRTP_PORT={PORT}\n")
        p = write_conf(os.path.join(self.d, "rx-sched"), f"audio-card = Loop\ndraws-rtp-env = {env}\n")
        row = scp.check(p, 600, synced=True, hear=self.hear(), own_sender=True, sender=self.Sender,
                        session=FakeSession())
        self.assertEqual(row["status"], "NOT MEASURED")
        self.assertIn("not sent from a card on this host", row["why"])
        self.assertEqual(self.events, [])

    def test_a_sender_that_ends_during_the_window_fails(self):
        p = self.private(f"audio-source = rtp:{GROUP}:{PORT}\naudio-card = CARDX\n")
        row = scp.check(p, 600, synced=True, hear=self.hear(end_early=1), own_sender=True, sender=self.Sender,
                        session=FakeSession())
        self.assertEqual(row["status"], "FAIL")
        self.assertIn("the own sender ended during the window (exit 1): Device or resource busy", row["why"])
        self.assertEqual(self.events[-1], ("stop",))

    def test_unsynchronized_clock_sends_nothing(self):
        p = self.private(f"audio-source = rtp:{GROUP}:{PORT}\naudio-card = CARDX\n")
        row = scp.check(p, 600, synced=False, hear=self.hear(), own_sender=True, sender=self.Sender,
                        session=FakeSession())
        self.assertEqual(row["status"], "FAIL")
        self.assertEqual(self.events, [])

    def test_without_the_flag_nothing_is_sent(self):
        p = self.private(f"audio-source = rtp:{GROUP}:{PORT}\naudio-card = CARDX\n")
        row = scp.check(p, 600, synced=True, hear=self.hear(), sender=self.Sender, session=FakeSession())
        self.assertEqual(row["status"], "PASS")
        self.assertNotIn("sender", row)
        self.assertEqual([e[0] for e in self.events], ["hear"])


class OwnSenderProcess(unittest.TestCase):
    """OwnSender against a stand-in child (python -c): its stderr is read and kept short, never printed."""

    def test_an_alsa_error_is_kept_without_the_device_name(self):
        line = '{"event": "rtp-send-start", "ok": false, "error": "[Errno 16] ALSA open hw:CARD=CARDX,DEV=0: ' \
               'Device or resource busy"}'
        snd = scp.OwnSender([sys.executable, "-I", "-c",
                             f"import sys; sys.stderr.write({line!r} + chr(10)); sys.exit(1)"]).start()
        snd.p.wait(timeout=10)
        snd.stop()
        self.assertEqual(snd.ended(), 1)
        self.assertEqual(snd.error, "Device or resource busy")

    def test_stop_ends_a_running_sender(self):
        snd = scp.OwnSender([sys.executable, "-I", "-c", "import time; time.sleep(60)"]).start()
        self.assertIsNone(snd.ended())
        t0 = time.monotonic()
        snd.stop()
        self.assertIsNotNone(snd.p.poll())
        self.assertLess(time.monotonic() - t0, scp.SENDER_STOP_S + 2)


class Kernel(unittest.TestCase):
    def test_receive_time_from_the_kernel(self):
        import live_110a
        rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        rx.setsockopt(socket.SOL_SOCKET, live_110a.SO_TIMESTAMPNS, 1)
        rx.bind(("127.0.0.1", 0))
        tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        before = time.time()
        tx.sendto(b"x" * 20, rx.getsockname())
        data, t = scp.recv_stamped(rx)
        self.assertEqual(data, b"x" * 20)
        self.assertGreaterEqual(t, before - 0.01)
        self.assertLess(t, time.time() + 0.01)
        rx.close()
        tx.close()


class Cli(unittest.TestCase):
    def test_own_sender_flag(self):
        seen = []
        orig = scp.check, scp.unit_env
        scp.check = lambda *a, **kw: seen.append(kw["own_sender"]) or {"status": "NOT MEASURED", "why": "x"}
        scp.unit_env = lambda: {}
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(scp.main(["--own-sender"]), 2)
                scp.main([])
        finally:
            scp.check, scp.unit_env = orig
        self.assertEqual(seen, [True, False])

    def test_seconds_too_short(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as e:
            scp.main(["--seconds", "10"])
        self.assertEqual(e.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
