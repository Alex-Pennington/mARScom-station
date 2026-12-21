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
import live_110a as live
import live_110d as appd


def fixture():
    args = ["--radio", "private-radio", "--feed", "/secret/live.sock", "--iface", "private-lan"]
    return {"parent": dict(active=True, enabled=True, fresh=True, argv=[*args, "--no-110d"],
                           modem_argv=["--rx-fast"], appc_argv=["--stream-48k"], events=[],
                           status=dict(modem_alive=True, dte_up=True, received=100, gaps=0, hostname="secret")),
            "companion": dict(active=True, fresh=True, argv=args, modem_argv=["--stream"], status=dict(received=100))}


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
        self.assertEqual(audit.evaluate({})["coverage"], "degraded")

    def test_archived_package_cannot_establish_check_coverage(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name in ("ale-rx", "appc_rx", "m110a_rx", "m110d_rx", "reencode_check.py"):
                (Path(tmp) / name).write_bytes(b"fixture")
            with patch.object(sys, "argv", ["audit", "--fixture-bin", tmp]), \
                    patch.object(sys, "stdout", new_callable=io.StringIO) as out:
                self.assertEqual(audit.main(), 1)
                self.assertEqual(json.loads(out.getvalue())["missing_worker_tools"], ["modem_tx_wav"])
                self.assertNotIn(tmp, out.getvalue())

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
