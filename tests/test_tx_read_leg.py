"""tools/tx_read_leg.py: choice 6's TX read step (issue #88), its verdicts, and its station side against a socket that
answers as gale-rx's control socket does.

  python3 -I tests/test_tx_read_leg.py

No station and no radio. Judge: the verdicts from stand-in replies, recorded on Gangleri's FT-897D (silent to opcode 10,
F7 and BD answering ff on receive). StationSide: the station side (READ_PY), run as the leg runs it over ssh, against a
Unix socket on a short path.
"""
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "tools"))

import tx_read_leg as tl  # noqa: E402


def reply(keyed_hex="", f7="ff", bd="ff", ptt_tx=False):
    return {"ok": True, "keyed": None if keyed_hex == "" else keyed_hex == "f0", "keyed_hex": keyed_hex,
            "f7": {"ptt_tx": ptt_tx, "po": 15, "hi_swr": None, "hex": f7}, "bd": {"hex": bd}}


class Judge(unittest.TestCase):
    def verdict(self, rep, har=None):
        lines = []
        rc = tl.run(("gangleri", "har"),
                    report=lambda st: {"fitted": True, "reply": rep} if st == "gangleri"
                    else (har or {"fitted": False}), out=lines.append)
        return rc, "\n".join(lines)

    def test_the_897d_as_recorded_passes(self):
        rc, out = self.verdict(reply())
        self.assertEqual(rc, 0, out)
        self.assertIn("PASS gangleri: opcode 10 is not answered", out)
        self.assertIn("PASS gangleri: F7's PTT bit reads not transmitting (ff)", out)

    def test_an_answering_10_reads_00_unkeyed(self):
        self.assertEqual(self.verdict(reply(keyed_hex="00"))[0], 0)
        rc, out = self.verdict(reply(keyed_hex="f0"))
        self.assertEqual(rc, 1, out)
        self.assertIn("FAIL gangleri: opcode 10", out)

    def test_f7_transmitting_or_silent_fails(self):
        for rep in (reply(f7="02", ptt_tx=True), reply(f7="")):
            rc, out = self.verdict(rep)
            self.assertEqual(rc, 1, out)

    def test_bd_must_answer_a_byte(self):
        rc, out = self.verdict(reply(bd=""))
        self.assertEqual(rc, 1, out)
        self.assertIn("FAIL gangleri: BD", out)

    def test_a_refused_read_fails_and_a_radio_with_no_read_is_not_run(self):
        no = {"fitted": True, "reply": {"ok": False, "reason": "CAT read failed: no answer"}}
        rc, out = self.verdict(reply(), har=no)
        self.assertEqual(rc, 1, out)
        head = {"fitted": True, "reply": {"ok": False, "reason": "the radio is the 857Draws unit: it offers no TX read"}}
        rc, out = self.verdict(reply(), har=head)
        self.assertEqual(rc, 0, out)
        self.assertIn("har: not run: the radio is the 857Draws unit", out)

    def test_an_old_gale_rx_without_the_request_fails(self):
        old = {"ok": False, "reason": "unknown request", "error": "unknown request"}
        rc, out = self.verdict(old)
        self.assertEqual(rc, 1, out)

    def test_no_station_read_fails(self):
        lines = []
        self.assertEqual(tl.run(("gangleri",), report=lambda st: {"fitted": False}, out=lines.append), 1)
        self.assertIn("FAIL no station's radio answered", "\n".join(lines))


class StationSide(unittest.TestCase):
    def serve(self, path, answers, asked):
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(path)
        srv.listen(4)
        self.addCleanup(srv.close)

        def loop():
            while True:
                try:
                    c, _ = srv.accept()
                except OSError:
                    return
                with c:
                    asked.append(json.loads(c.makefile().readline()))
                    c.sendall((json.dumps(answers.pop(0) if len(answers) > 1 else answers[0]) + "\n").encode())
        threading.Thread(target=loop, daemon=True).start()

    def run_side(self, path, idle="2"):
        def run(argv, input=None, **kw):
            host_args = argv[argv.index("python3"):]
            return subprocess.run([sys.executable, *host_args[1:]], input=input, capture_output=True, text=True,
                                  timeout=kw.get("timeout"))
        return tl.station_report("gangleri", run=run, sock=path)

    def test_it_asks_only_tx_read_and_reports_the_reply(self):
        with tempfile.TemporaryDirectory() as d:
            path, asked = os.path.join(d, "c.sock"), []
            self.serve(path, [reply()], asked)
            rep = self.run_side(path)
        self.assertEqual(asked, [{"cmd": "tx_read"}])
        self.assertEqual(rep["reply"], reply())

    def test_no_socket_is_not_fitted(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(self.run_side(os.path.join(d, "none.sock")), {"fitted": False})

    def test_a_station_keyed_by_another_step_is_waited_for(self):
        with tempfile.TemporaryDirectory() as d:
            path, asked = os.path.join(d, "c.sock"), []
            self.serve(path, [reply(f7="02", ptt_tx=True), reply()], asked)
            rep = self.run_side(path)
        self.assertEqual(len(asked), 2)
        self.assertEqual(rep["reply"], reply())


if __name__ == "__main__":
    unittest.main()
