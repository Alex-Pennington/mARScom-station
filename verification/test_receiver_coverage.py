# SPDX-License-Identifier: GPL-3.0-or-later
"""Read local examples and inject failures into the real live wrappers. No station access."""
import io
import json
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import receiver_coverage as audit

runtime = Path(sys.argv.pop(1))
sys.path.insert(0, str(runtime / "tools"))
import gale_rx
import receiver_audio
import rtp_send
import live_110a as live
import live_110d as appd


def fixture():
    args = ["--radio", "private-radio", "--feed", "/secret/live.sock", "--iface", "private-lan"]
    return {"parent": dict(active=True, enabled=True, fresh=True, argv=[*args, "--no-110d"],
                           modem_argv=["--rx-in", "-", "--rx-fast"], appc_argv=["--stream-48k"], events=[],
                           status=dict(modem_alive=True, dte_up=True, received=100, fed_frames=48000, gaps=0,
                                       zero_frames=0, lost=0, late=0, resyncs=0, modem_queue_drops=0, appa_crc_drops=0,
                                       hostname="secret")),
            "companion": dict(active=True, fresh=True, argv=args, modem_argv=["--stream"], events=[],
                              status=dict(received=100))}


class Coverage(unittest.TestCase):
    def test_examples_agree_but_do_not_establish_activation(self):
        for site in audit.RADIOS:
            r = audit.example(site)
            self.assertTrue(all(r["mapped"].values()))
            self.assertTrue(r["radio_table_matches"] and r["scanner"] and r["input_and_feed_agree"])
            self.assertTrue(r["parent_no_110d"] and r["companion_wanted"] and r["appc_path_declared"])
            self.assertEqual(r["scanner_input"], {"har": "H", "gangleri": "A"}[site])
            self.assertIn({"har": "RSP2", "gangleri": "RSPdx-R2"}[site], r["scanner_description"])
            self.assertFalse(r["worker_selection_in_map"])
            self.assertIsNone(r["enabled"])
            self.assertIsNone(r["runtime"])

    def test_appc_unavailable_real_event(self):
        # Stop at the socket boundary. The unavailable event is emitted before the parent starts.
        log = io.StringIO()
        with tempfile.TemporaryDirectory() as d, patch.object(live, "open_rtp", side_effect=InterruptedError), \
                patch("builtins.open", return_value=log), self.assertRaises(InterruptedError):
            live.run(types.SimpleNamespace(out_dir=d, status="", feed="", appc_rx=d + "/absent",
                                           group="", port=0, iface=""))
        snap = fixture()
        snap["parent"]["events"] = [json.loads(log.getvalue())]
        self.assertEqual(audit.evaluate(snap)["reasons"], ["appc-unavailable"])

    def test_appc_queue_full(self):
        snap = fixture()
        events = snap["parent"]["events"]
        receiver = object.__new__(live.AppC)
        receiver.worker = types.SimpleNamespace(is_alive=lambda: True)
        receiver.audio = queue.Queue(maxsize=1)
        receiver.event = events.append
        receiver.feed(0, b"one")
        receiver.feed(1, b"two")
        self.assertEqual(audit.evaluate(snap)["reasons"], ["appc-drop"])

    def test_exiting_appc_child(self):
        snap = fixture()
        with tempfile.TemporaryDirectory() as d:
            decoder = live.AppC("/bin/false", d, snap["parent"]["events"].append)
            try:
                decoder.feed(0, bytes(960))
                decoder.worker.join(timeout=3)
                self.assertFalse(decoder.worker.is_alive())
            finally:
                decoder.stop()
        self.assertIn("appc-error", audit.evaluate(snap)["reasons"])

    def test_exiting_d_child(self):
        snap = fixture()
        with subprocess.Popen(["/bin/false"], stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child, \
                patch.object(appd, "Feed"), patch.object(appd, "open_rtp", return_value=(None, None)):
            child.wait(timeout=2)
            args = types.SimpleNamespace(group="", port=0, iface="", radio="", feed="")
            with self.assertRaisesRegex(RuntimeError, "m110d_rx exited"):
                appd.run(args, child)
            snap["companion"]["active"] = child.poll() is None
        self.assertEqual(audit.evaluate(snap)["reasons"], ["110D-companion-unconfirmed"])

    def test_exclusive_owner_and_redaction(self):
        snap = fixture()
        self.assertEqual(audit.evaluate(snap)["coverage"], "observed")
        snap["parent"]["modem_argv"].append("--rx-110d")
        snap["parent"]["argv"].remove("--no-110d")
        self.assertEqual(audit.evaluate(snap)["reasons"], ["110D-double-receiver"])
        unknown = audit.evaluate({"parent": snap["parent"]})
        self.assertIn("110D-companion-state-unknown", unknown["reasons"])
        self.assertIsNone(unknown["companion_active"])
        snap["companion"]["active"] = False
        self.assertEqual(audit.evaluate(snap)["coverage"], "observed")
        snap["parent"]["status"].update(lost=1, zero_frames=480)
        snap["parent"]["events"].append({"event": "appc-error", "why": "secret"})
        report = audit.evaluate(snap)
        self.assertIn("parent-loss", report["reasons"])
        self.assertNotIn("secret", json.dumps(report))
        self.assertNotIn("private", json.dumps(report))
        for unknown in ({}, None, dict(fixture(), parent=None), dict(fixture(), companion=None)):
            self.assertEqual(audit.evaluate(unknown)["coverage"], "degraded")

    def test_archived_package_cannot_establish_check_coverage(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name in ("ale-rx", "appc_rx", "m110a_rx", "m110d_rx", "reencode_check.py"):
                (Path(tmp) / name).write_bytes(b"fixture")
            with patch.object(sys, "argv", ["audit", "--fixture-bin", tmp]), \
                    patch.object(sys, "stdout", new_callable=io.StringIO) as out:
                self.assertEqual(audit.main(), 1)
                self.assertEqual(json.loads(out.getvalue())["missing_worker_tools"], ["modem_tx_wav"])
                self.assertNotIn(tmp, out.getvalue())

    def test_modem_requires_stdin_and_interval_progress(self):
        for combined in (False, True):
            for args, count in (([], 1), (["--rx-in", "secret.raw"], 1), (["--rx-in=-"], 1),
                                (["--rx-in", "-", "--rx-in", "other"], 1), (["--rx-in", "-"], 0),
                                (["--rx-in", "-"], True), (["--rx-in", "-"], None)):
                snap = fixture()
                parent = snap["parent"]
                parent["modem_argv"] = ["--rx-fast", *args]
                if count is None:
                    del parent["status"]["fed_frames"]
                else:
                    parent["status"]["fed_frames"] = count
                if combined:
                    parent["argv"].remove("--no-110d")
                    parent["modem_argv"].append("--rx-110d")
                    snap["companion"]["active"] = False
                with self.subTest(combined=combined, args=args, count=count):
                    report = audit.evaluate(snap)
                    self.assertEqual(report["coverage"], "degraded")
                    self.assertNotIn("secret", json.dumps(report))
                    self.assertTrue(set(report["reasons"]) & {"110A-live-input-unconfirmed",
                                                               "parent-no-modem-progress"})

    def test_feed_queue_overflow_and_refusal_are_distinct(self):
        for label in ("parent", "companion"):
            snap = fixture()
            events = snap[label]["events"]
            events.append(dict(event="feed", ok=False, why="live modem did not verify the burst (quality-rejected)"))
            good = audit.evaluate(snap)
            self.assertEqual(good["coverage"], "observed")
            self.assertEqual(good["feed_events"][label]["refused"], 1)
            feed = object.__new__(live.Feed)
            feed.q, feed.event = queue.Queue(maxsize=1), events.append
            feed.put({"burst": 1})
            feed.put({"burst": 2})
            self.assertEqual(audit.evaluate(snap)["reasons"], [label + "-feed-queue-full"])
            events[:] = [dict(event="feed", ok=False, why="private details")]
            report = audit.evaluate(snap)
            self.assertEqual(report["reasons"], [label + "-feed-error"])
            self.assertNotIn("private", json.dumps(report))
            del snap[label]["events"]
            self.assertEqual(audit.evaluate(snap)["reasons"], [label + "-events-unknown"])

    def test_failures_and_unreported_counters(self):
        for name in ("appa_crc_drops", "modem_queue_drops", "lost", "late", "resyncs", "zero_frames", "gaps"):
            for value in (1, False, -1, None):
                snap = fixture()
                c = snap["parent"]["status"]
                if value is None:
                    del c[name]
                else:
                    c[name] = value
                with self.subTest(name=name, value=value):
                    self.assertEqual(audit.evaluate(snap)["coverage"], "degraded")
        snap = fixture()
        snap["parent"]["status"]["appa_crc_drops"] = 1
        self.assertEqual(audit.evaluate(snap)["reasons"], ["parent-appa-crc-drops"])

    def test_received_but_late_packets_do_not_prove_coverage(self):
        stream = live.Stream()
        pcm = bytes(480 * 2)
        stream.on_rtp(rtp_send.rtp_pack(100, 48000, 6, pcm))
        self.assertEqual(len(list(stream.take())), 1)  # drain the priming packet before the interval
        before = stream.c.copy()
        for i in range(100):
            stream.on_rtp(rtp_send.rtp_pack(i, i * 480, 6, pcm))
            self.assertFalse(list(stream.take()))
        delta = stream.c - before
        self.assertEqual((delta["received"], delta["late"]), (100, 100))
        for name in ("parent", "companion"):
            snap = fixture()
            snap[name]["status"].update(delta)
            faults = audit.evaluate(snap)["reasons"]
            self.assertIn(name + "-no-rtp-evidence", faults)
            self.assertIn(name + "-loss", faults)

    def test_effective_options_and_numeric_ports(self):
        snap = fixture()
        snap["parent"]["argv"] += ["--port", "05004"]
        snap["companion"]["argv"] += ["--port=5004"]
        self.assertEqual(audit.evaluate(snap)["coverage"], "observed")
        for args in (["--iface=other"], ["--feed=other"], ["--radio", "other"], ["--group=other"],
                     ["--port=5005"], ["--port=invalid"], ["--port", "65535"], ["--iface"]):
            one = fixture()
            one["companion"]["argv"] += args
            with self.subTest(args=args):
                self.assertEqual(audit.evaluate(one)["coverage"], "degraded")
        for label in ("parent", "companion"):
            for args in (["--ifa=other"], ["--fee=other"], ["--rad", "other"], ["--po", "5008"],
                         ["--gro=other"], ["--no-11"]):
                one = fixture()
                one[label]["argv"] += args
                with self.subTest(label=label, args=args):
                    self.assertEqual(audit.evaluate(one)["coverage"], "degraded")
        snap["companion"]["argv"] += ["--iface=other", "--iface", "private-lan"]
        self.assertEqual(audit.evaluate(snap)["coverage"], "observed")

    def test_worker_usability_independent_of_hashes(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name in audit.WORKER_TOOLS:
                path = Path(tmp) / name
                path.write_bytes(b"identical")
                path.chmod(0o600 if name.endswith(".py") else 0o700)

            def inspect():
                with patch.object(sys, "argv", ["audit", "--fixture-bin", tmp]), \
                        patch.object(sys, "stdout", new_callable=io.StringIO) as out:
                    code = audit.main()
                    return code, json.loads(out.getvalue())

            code, before = inspect()
            self.assertEqual(code, 0)
            (Path(tmp) / "modem_tx_wav").chmod(0o600)
            code, after = inspect()
            self.assertEqual(code, 1)
            self.assertEqual(before["fixture_sha256"], after["fixture_sha256"])
            self.assertEqual(after["missing_worker_tools"], [])
            self.assertEqual(after["unusable_worker_tools"], ["modem_tx_wav"])

    def test_audio_reference_is_independent_of_the_sender(self):
        # Substitute the file PCM at its input boundary. No audio device.
        with patch.object(receiver_audio, "virtual_capture", side_effect=lambda _w, data, _s: data):
            for drop in (None, 24000):
                good = receiver_audio.compare(None, rtp_send, live, drop)
                self.assertTrue(good["identical"])
                with patch.object(rtp_send, "le_to_be", side_effect=lambda data: data):
                    bad = receiver_audio.compare(None, rtp_send, live, drop)
                self.assertFalse(bad["identical"])
                self.assertEqual(good["loop_dbfs"], bad["loop_dbfs"])
                self.assertNotEqual(bad["direct_dbfs"], bad["loop_dbfs"])

    def test_stale_sibling_and_different_stream(self):
        snap = fixture()
        snap["companion"]["fresh"] = False
        snap["companion"]["argv"] += ["--port", "5008"]
        self.assertEqual(audit.evaluate(snap)["reasons"],
                         ["110D-companion-unconfirmed", "110D-route-mismatch"])

    def test_routing_requires_closed_recording_and_explicit_worker_gate(self):
        cfg = dict(gale_rx.DEFAULTS, **{"recorded-decode-worker": "yes", "decode": "yes"})
        side = {"closed": True, "service": "fixture"}
        tables = {"fixture": {"receive": {"overflow_engine": True}}}
        eligible = gale_rx.worker_eligible
        self.assertTrue(eligible(cfg, tables, side))
        self.assertFalse(eligible(cfg, {}, side))
        cfg["recorded-decode-services"] = "example, fixture"
        self.assertTrue(eligible(cfg, {}, side))
        self.assertFalse(eligible(cfg, tables, dict(side, closed=False)))
        for switch in ("recorded-decode-worker", "decode"):
            self.assertFalse(eligible({**cfg, switch: "no"}, tables, side))
        self.assertIn("cat", gale_rx.recorder_argv("CODEC", 1, "rtp:239.192.85.9:5008:lo"))
        # Only check argument selection. Never look up a sound card or start a recorder.
        with patch.object(gale_rx, "arecord_bin", return_value="arecord"), \
                patch.object(gale_rx, "check_card", return_value="fixture"):
            self.assertEqual(gale_rx.recorder_argv("Draws857", 1, "")[:3], ["arecord", "-D", "fixture"])


if __name__ == "__main__":
    unittest.main()
