#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""tools/payload_modes_leg.py: the tables the payload mode step reads (Step 0's service and its payload modes).

  python3 -I tests/test_payload_modes_leg.py

The service is the one the tables opt in for Step 0, never one the code names. The step itself, its refusals, its
verdicts and its clean-up are judged by a run on a real core; no test here answers in place of one.
"""
import json
import os
import shutil
import sys
import tempfile
import unittest
from collections import deque
from types import SimpleNamespace
from unittest.mock import patch

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "tools"))

import payload_modes_leg as pl  # noqa: E402
import services  # noqa: E402
import gale_tx  # noqa: E402
import gale_rx  # noqa: E402

MODES = ["600S", "75S", "75L", "1200S"]


class Step0Side(unittest.TestCase):
    """The station side reads the tables' Step 0 service with tools/services.py step0_service."""

    def setUp(self):
        os.makedirs(os.environ.get("TMPDIR") or ".", exist_ok=True)
        self.d = tempfile.mkdtemp(prefix="payload-step0-")
        self.addCleanup(shutil.rmtree, self.d)
        shipped = os.path.join(ROOT, "plans", "services")
        self.files = []
        for name in sorted(os.listdir(shipped)):
            if name.endswith(".json"):
                shutil.copyfile(os.path.join(shipped, name), os.path.join(self.d, name))
                os.chmod(os.path.join(self.d, name), 0o644)
                self.files.append(name)

    def side(self):
        return pl.step0_side(lambda: services.step0_service(self.d, os.getuid()))

    def table(self, name):
        with open(os.path.join(self.d, name)) as f:
            return json.load(f)

    def put(self, name, t):
        with open(os.path.join(self.d, name), "w") as f:
            json.dump(t, f)

    def opted(self):
        return [n for n in self.files if self.table(n)["keying"].get("step0_bench") is True]

    def test_the_shipped_tables_opt_in_one_service_with_payload_modes(self):
        [name] = self.opted()
        r = self.side()
        t = self.table(name)
        self.assertEqual(r, {"ok": True, "service": t["service"], "payload_modes": t["radio"]["payload_modes"]})
        self.assertTrue(r["payload_modes"])

    def test_shipped_and_fixture_tables_list_every_standard_payload_mode(self):
        modes = self.table("amateur.json")["radio"]["payload_modes"]
        with open(os.path.join(HERE, "fixtures", "services", "amateur.json")) as f:
            fixture = json.load(f)["radio"]["payload_modes"]
        self.assertEqual(modes, fixture)
        self.assertEqual(modes[:4], MODES)
        end = len(gale_tx.STANDARD)
        self.assertCountEqual(modes[:end], gale_tx.STANDARD)
        appd = [f"D{wid}{il}" for wid in range(14) for il in ("USML" if wid else "SML")]
        appc = [f"C{rate}{il}" for rate in (3200, 4800, 6400, 8000, 9600)
                for il in ("US", "VS", "S", "M", "L", "VL")] + ["C12800US"]
        self.assertEqual(modes[end:], appd + appc)

    def test_controller_accepts_sis_compose_metadata_for_every_listed_mode(self):
        table = self.table("amateur.json")
        name = table["service"]
        queue = deque()
        client = SimpleNamespace(service=name, sap=13, sock=object(), payload_metadata=queue)
        runner = SimpleNamespace(tables={name: table}, conf={"sap-automatic": "14"},
                                 sis=SimpleNamespace(clients={1: client}))
        with patch.object(gale_rx.sis, "peer_pid", return_value=1):
            for mode in table["radio"]["payload_modes"]:
                req = {"service": name, "sap": 13, "sha256": "a" * 64, "payload_mode": mode}
                self.assertEqual(gale_rx.Runner.req_sis_payload_mode(runner, req, object()), {"ok": True}, mode)
                self.assertEqual(queue.pop()[1], mode)

    def test_none_opted_in_is_refused(self):
        [name] = self.opted()
        t = self.table(name)
        t["keying"].pop("step0_bench")
        self.put(name, t)
        r = self.side()
        self.assertFalse(r["ok"])
        self.assertIn("exactly one", r["why"])

    def test_two_opted_in_is_refused(self):
        [name] = self.opted()
        t = self.table(name)
        t["service"] = "svc-b"   # a second table, the first's copy under another service, also opted in
        self.put("svc-b.json", t)
        os.chmod(os.path.join(self.d, "svc-b.json"), 0o644)
        self.assertEqual(services.load_all(self.d, owner_uid=os.getuid(), quiet=True).keys(), {t["service"],
                         self.table(name)["service"]})
        r = self.side()
        self.assertFalse(r["ok"])
        self.assertIn("exactly one", r["why"])


if __name__ == "__main__":
    unittest.main()
