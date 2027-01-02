"""tools/key_order_leg.py: choice 6's controller-only step, its verdicts, and its station side against a real gale-key.

  python3 -I tests/test_key_order_leg.py

No station. Judge: the verdicts from stand-in reports. StationSide: the station side (ORDER_PY), run as the leg runs
it over ssh (a stand-in ssh that runs it here), against tools/gale_key.py's own Service behind a socket, with the peer
in a user session as an ssh session is: a gale-key that took an order from outside the controller's unit fails the
step.
"""
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
import unittest.mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "tools"))
sys.path.insert(0, HERE)

import key_order_leg as kl  # noqa: E402
import gale_key  # noqa: E402
import test_gale_key as tgk  # noqa: E402

# An ssh session's process: a user session scope, never the controller's unit (gale-rx.service)
SESSION_CGROUP = "0::/user.slice/user-1000.slice/session-7.scope\n"


def report(keyed_after=False, used_after=3, reason=f"{kl.REFUSAL}: the peer does not run in gale-rx.service; not keyed",
           ok=False, cgroup="resolved", lines_after=None, prepare=True):
    """A station side's report: gale-key idle, both orders refused as not from the controller, nothing keyed."""
    st = {"ok": True, "keyed": False, "controller_cgroup": cgroup, "lines": {"rts": False, "dtr": False}}
    rep = {"ok": ok, "exit": kl.EXIT_REFUSED, "reason": reason, "keyed": False}
    after = dict(st, keyed=keyed_after, lines=lines_after or {"rts": False, "dtr": False})
    return {"fitted": True, "before": {"status": st, "last_key_ns": 3},
            "replies": {"key": rep, **({"prepare": dict(rep)} if prepare else {})},
            "after": {"status": after, "last_key_ns": used_after}}


class Judge(unittest.TestCase):
    def verdict(self, rep, stations=("gangleri",)):
        lines = []
        rc = kl.run(stations, report=lambda st: rep if st == "gangleri" else {"fitted": False}, out=lines.append)
        return rc, "\n".join(lines)

    def test_refused_as_not_from_the_controller_and_nothing_keyed_passes(self):
        rc, out = self.verdict(report())
        self.assertEqual(rc, 0, out)
        self.assertIn("PASS gangleri: a key order from a process outside the controller's unit: refused", out)
        self.assertIn("PASS gangleri: after: nothing keyed", out)

    def test_a_refusal_by_a_later_gate_fails(self):
        """The controller check gone, the order falls to the next gate (no token): that is no proof."""
        rc, out = self.verdict(report(reason="no operator confirmation: ask the service to prepare the send"))
        self.assertEqual(rc, 1, out)
        self.assertIn("refused by a later gate", out)

    def test_an_order_taken_fails(self):
        rc, out = self.verdict(report(ok=True, reason=""))
        self.assertEqual(rc, 1, out)
        self.assertIn("was taken", out)

    def test_a_key_after_the_orders_fails(self):
        for rep in (report(keyed_after=True), report(used_after=4), report(lines_after={"rts": True, "dtr": False})):
            rc, out = self.verdict(rep)
            self.assertEqual(rc, 1, out)
            self.assertIn("FAIL gangleri: after:", out)

    def test_no_controller_cgroup_proves_nothing_and_fails(self):
        rc, out = self.verdict(report(cgroup="unresolved"))
        self.assertEqual(rc, 1, out)
        self.assertIn("a refusal here would prove nothing", out)

    def test_a_missing_reply_fails(self):
        rc, out = self.verdict(report(prepare=False))
        self.assertEqual(rc, 1, out)
        self.assertIn("the prepare order got no reply", out)

    def test_a_radio_head_is_not_run_and_none_fitted_fails(self):
        rc, out = self.verdict(report(), stations=("gangleri", "har"))
        self.assertEqual(rc, 0, out)
        self.assertIn("har: not run: no gale-key socket there", out)
        lines = []
        self.assertEqual(kl.run(("har",), report=lambda st: {"fitted": False}, out=lines.append), 1)
        self.assertIn("FAIL no station has gale-key fitted", "\n".join(lines))

    def test_the_refusal_words_are_gale_key_s(self):
        with open(os.path.join(ROOT, "tools", "gale_key.py"), encoding="utf-8") as f:
            self.assertIn(f'why = (f"{kl.REFUSAL}: ', f.read())


class StationSide(tgk.InProcess):
    """ORDER_PY against tools/gale_key.py's Service, through a socket, run as the leg runs it over ssh."""

    def setUp(self):
        super().setUp()
        # the peer as an ssh session is: a user session scope (gale-key's --test-fakes stand-in for /proc)
        p = unittest.mock.patch.dict(os.environ, {"GALE_KEY_TEST_PEER_CGROUP": SESSION_CGROUP})
        p.start()
        self.addCleanup(p.stop)
        self.enable_air()
        self.path = os.path.join(tempfile.mkdtemp(prefix="kol.", dir=self.d), "key.sock")
        self.srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.srv.bind(self.path)
        self.srv.listen(4)
        self.stop = False
        self.served, self.replies = [], []
        t = threading.Thread(target=self.serve, daemon=True)
        t.start()
        self.addCleanup(self.close)

    def close(self):
        self.stop = True
        self.srv.close()

    def serve(self):
        while not self.stop:
            try:
                conn, _ = self.srv.accept()
            except OSError:
                return
            with conn:
                buf = b""
                while b"\n" not in buf:
                    d = conn.recv(65536)
                    if not d:
                        break
                    buf += d
                req = json.loads(buf.split(b"\n", 1)[0])
                self.served.append(req.get("cmd"))
                rep = self.s.handle(req, os.getuid() + 1, os.getpid())
                self.replies.append((req.get("cmd"), rep))
                conn.sendall((json.dumps(rep) + "\n").encode())

    def ssh(self, argv, input=None, **kw):
        """A stand-in ssh: the station side runs here, as `python3 -I - SOCKET IDLE_S` runs on the station."""
        i = argv.index("python3")
        return subprocess.run([sys.executable] + argv[i + 1:i + 3] + [self.path, "5"], input=input, **kw)

    def run_leg(self):
        lines = []
        rc = kl.run(("gangleri",), report=lambda st: kl.station_report(st, run=self.ssh), out=lines.append)
        return rc, "\n".join(lines)

    def test_gale_key_refuses_an_order_from_outside_the_controller_and_nothing_keys(self):
        rc, out = self.run_leg()
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.served, ["status", "key", "prepare", "status"])
        self.assertIn("PASS gangleri: a key order from a process outside the controller's unit: refused (exit 2)", out)
        self.assertIn("PASS gangleri: a prepare order from a process outside the controller's unit: refused", out)
        self.assertIn("PASS gangleri: after: nothing keyed", out)
        self.assertNotIn("key-up", self.events())
        # the refusal is the source check's, not a gate after it: gale-key names the controller and not the core
        for cmd, rep in self.replies:
            if cmd in ("key", "prepare"):
                self.assertIn("orders come from the station controller only", rep.get("reason", ""), (cmd, rep))
                self.assertNotIn("the core does not answer", rep.get("reason", ""), (cmd, rep))

    def test_the_same_order_from_the_controller_s_unit_is_not_refused_as_outside_it(self):
        """The check tells the two apart: with the peer in the controller's unit the orders pass the source check
        (and fall to later gates, still keying nothing), so the step fails."""
        with unittest.mock.patch.dict(os.environ, {"GALE_KEY_TEST_PEER_CGROUP": tgk.CONTROLLER_CGROUP}):
            rc, out = self.run_leg()
        self.assertEqual(rc, 1, out)
        self.assertIn("refused by a later gate", out)
        self.assertNotIn("key-up", self.events())
        # the source check let the order by: the refusal is a later gate's (here the core's status, which nothing
        # answers in this fixture), and it does not name the controller
        for cmd, rep in self.replies:
            if cmd in ("key", "prepare"):
                self.assertNotIn("orders come from the station controller only", rep.get("reason", ""), (cmd, rep))
                self.assertFalse(rep.get("ok"), (cmd, rep))


class Ssh(unittest.TestCase):
    def test_no_socket_is_not_fitted_and_a_dead_station_is_a_driver_error(self):
        def local(argv, input=None, **kw):
            i = argv.index("python3")
            return subprocess.run([sys.executable] + argv[i + 1:i + 3] + ["/nonexistent/key.sock", "1"],
                                  input=input, **kw)
        self.assertEqual(kl.station_report("har", run=local), {"fitted": False})

        def dead(argv, input=None, **kw):
            return subprocess.CompletedProcess(argv, 255, "", "ssh: connect to host har port 22: No route to host\n")
        with self.assertRaises(kl.DriverError) as cm:
            kl.station_report("har", run=dead)
        self.assertIn("No route to host", str(cm.exception))

    def test_the_station_side_sends_no_wav_channel_or_token(self):
        for field in ('"wav"', '"channel"', '"token"', '"tone"'):
            self.assertNotIn(field, kl.ORDER_PY)


if __name__ == "__main__":
    unittest.main()
