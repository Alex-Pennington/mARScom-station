#!/usr/bin/env python3
"""A live burst's content check, end to end on the rehearsal stand (test_rehearse_sis.py): the real
message core, the real station controller, a fake radio. This test plays the live decoder: it gives
gale-rx one burst and then the check's record on the live socket, as tools/live_110a.py does, and
reads the in-box row from the core's API. The burst is there at once, marked waiting, and the mark
changes when the record arrives. Skipped where the rehearsal is.
"""
import base64
import hashlib
import json
import os
import shutil
import socket
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_rehearse_sis as stand  # noqa: E402  as a module: its own tests do not run again here

RADIO = "ft897d"


class LiveCheckChain(stand.Rehearsal):
    evidence = []

    @classmethod
    def start_unit(cls, kind, argv, cwd):
        if kind == "ctl":  # gale-rx.conf is written by now; the live socket is this test's addition
            cls.live_sock = cls.p("run", "live.sock")
            with open(cls.p("priv/gale-rx.conf"), "a") as f:
                f.write(f"live-socket = {cls.live_sock}\n")
        # The user manager starts the units, so they take nothing from this process: no new
        # privileges (no sudo), and a HOME inside the stand.
        run, wrap = shutil.which("systemd-run"), cls.p("bin/systemd-run")
        with open(wrap, "w") as f:
            f.write(f'#!/bin/sh\nexec {run} -p NoNewPrivileges=yes "$@"\n')
        os.chmod(wrap, 0o755)
        cls.run_bin, cls.env["HOME"] = wrap, cls.d
        super().start_unit(kind, argv, cwd)

    def live(self, msg):
        with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as s:
            s.settimeout(30)
            s.connect(self.live_sock)
            s.send(json.dumps(msg).encode())
            return json.loads(s.recv(65536))

    def row(self, mid):
        rows = self.api(cmd="get", id=mid).get("inbox")
        return rows[0] if rows else {}

    def state(self, mid):
        return (self.row(mid).get("check") or {}).get("state")

    def heard(self, number, data):
        """One live burst; its in-box row's id once it shows as waiting."""
        self.wait(lambda: self.live({"radio": RADIO, "burst": number, "waveform": "110A", "rate": 600, "bf": 360,
                                     "complete": True, "data_b64": base64.b64encode(data).decode()}).get("ok"),
                  "the burst to reach the core")
        mid = "DEC-" + hashlib.sha256(data).hexdigest()[:12]
        self.wait(lambda: self.state(mid) == "waiting", f"{mid} waiting")
        return mid

    def check(self, number, data, verdict, verified, why=None):
        rep = self.live({"radio": RADIO, "burst": number, "sha256": hashlib.sha256(data).hexdigest(),
                         "check": {"verdict": verdict, "payload_bytes": len(data), "verified_bytes": verified,
                                   **({"why": why} if why else {})}})
        self.assertTrue(rep.get("ok"), rep)

    def test_the_mark_follows_the_check(self):
        # The last one as content_check gives it where only the last data bits are open: not verified, not wrong.
        for number, (text, verdict, verified, want, why) in enumerate(
                ((b"CHECK CHAIN GOOD\r\n", "content ok", None, "good", None),
                 (b"CHECK CHAIN WRONG\r\n", "content wrong", 0, "wrong", "last bits check NOT REAL"),
                 (b"CHECK CHAIN OPEN\r\n", "content not verifiable", 16, "part",
                  "last bits check NOT VERIFIABLE in the last 12 data bits")), start=1):
            with self.subTest(want=want):
                mid = self.heard(number, text)
                before = self.api(cmd="status").get("checks")
                sent = time.monotonic()
                self.check(number, text, verdict, len(text) if verified is None else verified, why)
                self.wait(lambda: self.state(mid) == want, f"{mid} {want}", timeout=20)
                took = time.monotonic() - sent  # read each 0.2 s by the stand
                self.assertGreater(self.api(cmd="status")["checks"], before)
                check = self.row(mid)["check"]
                self.assertIn(why or "verified every byte", check.get("why", ""))
                if want == "part":
                    self.assertEqual((check.get("verified"), check.get("bytes")), (verified, len(text)))
                self.assertEqual(self.message(mid)["state"], "unverified")  # the mark is all that changed
                self.note(f"{mid}: waiting, then {want}, {took:.1f} s after the record")


for name in [n for n in vars(stand.Rehearsal) if n.startswith("test_")]:
    setattr(LiveCheckChain, name, None)


if __name__ == "__main__":
    unittest.main(verbosity=2)
