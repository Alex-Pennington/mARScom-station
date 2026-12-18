#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""tests/rt_services.py's readers, the stand's three test services (tests/rt_stand.py) and the template they are made
by (tests/make_test_services.py), without a stand.

  python3 -I tests/test_rt_services.py
"""
import json
import os
import re
import shutil
import socket
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import make_test_services as mts  # noqa: E402
import rt_services  # noqa: E402
import rt_stand  # noqa: E402
import services  # noqa: E402  (tools/, on the path through rt_stand)

SV = rt_stand.SECOND
A, B = rt_stand.address(rt_stand.STATIONS[0], SV), rt_stand.address(rt_stand.STATIONS[1], SV)


def sent_row(**kw):
    return {"id": "QQ9AAA1-7", "service": SV, "from": A, "to": B, "receipted": True,
            "receipt": {"by": B, "receipt_id": "QQ9BBB2-3"}, **kw}


def table(sv):
    with open(rt_stand.SERVICE_FILES[sv][0], encoding="utf-8") as f:
        return json.load(f)


def dials(sv):
    with open(rt_stand.SERVICE_FILES[sv][1], encoding="utf-8") as f:
        return {r["label"]: r["dial_hz"] for r in json.load(f)["channels"]}


class TestServices(unittest.TestCase):
    """The three test services: one template, three sets of values."""

    def test_the_written_files_are_what_the_template_makes(self):
        self.assertEqual(mts.main(["--check"]), 0, "run python3 -I tests/make_test_services.py")

    def test_the_stand_works_the_three_test_services(self):
        self.assertEqual(sorted(rt_stand.SERVICES), sorted(mts.VALUES))
        self.assertEqual(len(set(rt_stand.SERVICES)), 3)
        self.assertEqual({rt_stand.display_name(sv) for sv in rt_stand.SERVICES}, {"AMARS", "AFMARS", "ARS"})

    def test_each_table_loads_through_the_loader(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as d:
            for sv in rt_stand.SERVICES:
                shutil.copyfile(rt_stand.SERVICE_FILES[sv][0], os.path.join(d, f"{sv}.json"))
                os.chmod(os.path.join(d, f"{sv}.json"), 0o644)
            os.chmod(d, 0o755)
            loaded = services.load_all(d, owner_uid=os.getuid(), caller="test", quiet=True)
            self.assertEqual(sorted(loaded), sorted(rt_stand.SERVICES), services.refused())

    def test_every_table_has_every_column_of_the_template(self):
        def columns(schema, where=""):
            for k, kind in schema.items():
                if kind == "ignored" or k in services.OPTIONAL:
                    continue
                if isinstance(kind, dict):
                    yield from columns(kind, where + k + ".")
                else:
                    yield where + k

        def has(t, col):
            for part in col.split("."):
                if not isinstance(t, dict) or part not in t:
                    return False
                t = t[part]
            return True
        for sv in rt_stand.SERVICES:
            missing = [c for c in columns(services.SCHEMA) if not has(table(sv), c)]
            self.assertEqual(missing, [], sv)

    def test_the_template_refuses_a_missing_or_an_unknown_value(self):
        good = mts.VALUES[rt_stand.SERVICE]["table"]
        with self.assertRaisesRegex(mts.TemplateError, "no value for column keying.identity_file"):
            mts.fill(services.SCHEMA["keying"], {k: v for k, v in good["keying"].items() if k != "identity_file"}, "keying.")
        with self.assertRaisesRegex(mts.TemplateError, "a value for no column: keying.extra"):
            mts.fill(services.SCHEMA["keying"], dict(good["keying"], extra=1), "keying.")

    def test_the_values_differ_between_services(self):
        """Its own address rule, channels, calling channel and keys, in each."""
        rows = {sv: table(sv) for sv in rt_stand.SERVICES}
        for what, get in (("address rule", lambda t: t["keying"]["call_pattern"]),
                          ("identity file", lambda t: t["keying"]["identity_file"]),
                          ("calling channel", lambda t: t["receive"]["park_channel"]),
                          ("priority", lambda t: json.dumps(t["priority"]))):
            got = [get(t) for t in rows.values()]
            self.assertEqual(len(set(got)), len(got), f"{what}: {got}")
        labels = [set(dials(sv)) for sv in rt_stand.SERVICES]
        hz = [set(dials(sv).values()) for sv in rt_stand.SERVICES]
        for i in range(len(labels)):
            for j in range(i + 1, len(labels)):
                self.assertFalse(labels[i] & labels[j])
                self.assertFalse(hz[i] & hz[j])

    def test_each_service_calls_on_its_own_channel_inside_its_own_rules(self):
        for sv in rt_stand.SERVICES:
            t, ch = table(sv), dials(sv)
            park = t["receive"]["park_channel"]
            self.assertIn(park, ch, sv)
            for label, hz in ch.items():
                self.assertTrue(label.startswith("Q"), label)   # made up: a Q prefix is never issued
                self.assertIsNone(services.key_refusal(t, hz), f"{sv} {label}")
            with open(os.path.join(rt_stand.SERVICE_FILES[sv][2], t["receive"]["scan_plan"]), encoding="utf-8") as f:
                plan = f.read()
            self.assertEqual(sorted(re.findall(r"^chan \d+ (\S+) " + sv + r"\b", plan, re.M)), sorted(ch))
        # the round trip's service answers ALE calls under automatic control on its calling channel
        t = table(rt_stand.SERVICE)
        self.assertIn("ale", t["radio"]["waveforms"])
        self.assertIn("ale", t["messages"]["automatic_modes"])
        self.assertIsNone(services.key_refusal(t, dials(rt_stand.SERVICE)[t["receive"]["park_channel"]], automatic=True))

    def test_gale_rx_parks_on_the_round_trips_service_with_every_service_on(self):
        """tools/gale_rx.py table_park: services with a schedule first, then name order."""
        order = sorted(rt_stand.SERVICES, key=lambda n: (not table(n)["receive"]["schedule_source"], n))
        self.assertEqual(order[0], rt_stand.SERVICE)

    def test_each_station_works_every_service_from_an_address_of_each(self):
        seen = set()
        for s in rt_stand.STATIONS:
            self.assertEqual(s["services"], rt_stand.SERVICES)
            self.assertEqual(s["call"], rt_stand.address(s, rt_stand.SERVICE))
            mine = [rt_stand.address(s, sv) for sv in rt_stand.SERVICES]
            self.assertEqual(len(set(mine)), len(mine), mine)
            for sv, addr in zip(rt_stand.SERVICES, mine):
                self.assertTrue(re.fullmatch(table(sv)["keying"]["call_pattern"], addr), (sv, addr))
                self.assertTrue(addr.startswith("QQ"), addr)
            seen.update(mine)
        self.assertEqual(len(seen), 2 * len(rt_stand.SERVICES))


class StandPaths(unittest.TestCase):

    def test_deep_stand_keeps_only_sockets_in_runtime_directory(self):
        with tempfile.TemporaryDirectory(prefix="d" * 70) as root:
            a, b = rt_stand.STATIONS
            st = rt_stand.Station(a, root, b, "core", root, root, None)
            try:
                self.assertTrue(st.p("bin").startswith(root + "/"))
                self.assertFalse(st.run_dir.startswith(root + "/"))
                for path in (st.ctl_sock, st.key_sock, *st.sis_socks.values()):
                    with socket.socket(socket.AF_UNIX) as sock:
                        sock.bind(path)
            finally:
                st.close()
            self.assertFalse(os.path.exists(st.run_dir))

    def test_both_stations_build_without_key_limits(self):
        units = rt_stand.Units("captest", {}, os.environ.get("TMPDIR") or ".")
        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as d:
            st = [rt_stand.Station(s, d, rt_stand.STATIONS[1 - i], "core", d, d, units) for i, s in enumerate(rt_stand.STATIONS)]
            try:
                for x in st:
                    x.build()
                    for rel in ("gk/gale-key.conf", "priv/gale-rx.conf"):
                        with open(x.p(rel), encoding="utf-8") as f:
                            settings = {line.partition("=")[0].strip() for line in f}
                        self.assertTrue(settings.isdisjoint({"max-key-s", "key-per-hour"}))
                self.assertTrue(any(x.head for x in st), "the stand has a radio head")
            finally:
                for x in st:
                    x.close()


class Readers(unittest.TestCase):
    def test_log_events_after_skip_and_unreadable(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as d:
            p = os.path.join(d, "x.jsonl")
            with open(p, "w", encoding="utf-8") as f:
                f.write('{"event": "a"}\nnot json\n{"event": "b"}\n[1]\n')
            self.assertEqual(rt_services.log_len(p), 4)
            self.assertEqual([e["event"] for e in rt_services.log_events(p)], ["a", "b"])
            self.assertEqual([e["event"] for e in rt_services.log_events(p, 1)], ["b"])
            self.assertEqual(rt_services.log_events(os.path.join(d, "none")), [])
            self.assertEqual(rt_services.log_len(os.path.join(d, "none")), 0)

    def test_heard_in_takes_only_delivered_bursts_of_the_service_on_the_channel(self):
        ev = [{"event": "live-burst", "ok": True, "service": SV, "channel": "MTEST1", "delivered": 1},
              {"event": "live-burst", "ok": True, "service": rt_stand.THIRD, "channel": "MTEST1", "delivered": 1},
              {"event": "live-burst", "ok": True, "service": SV, "channel": "MTEST2", "delivered": 1},
              {"event": "live-burst", "ok": False, "service": SV, "channel": "MTEST1"},
              {"event": "live-burst", "ok": True, "service": SV, "channel": "MTEST1", "to": "5066 node"},
              {"event": "tune", "service": SV, "channel": "MTEST1"}]
        self.assertEqual(rt_services.heard_in(ev, SV, "MTEST1"), ev[:1])

    def test_keyed_in(self):
        ev = [{"event": "key-up", "service": SV}, {"event": "key-up", "service": rt_stand.THIRD},
              {"event": "key-down", "service": SV}]
        self.assertEqual(rt_services.keyed_in(ev, SV), ev[:1])


class MessageProblems(unittest.TestCase):
    def setUp(self):
        self.got = {"id": "QQ9AAA1-7", "service": SV, "from": A, "to": B}
        self.receipt = {"id": "QQ9BBB2-3", "service": SV}

    def test_all_in_the_service_is_no_problem(self):
        self.assertEqual(rt_services.message_problems(sent_row(), self.got, self.receipt, A, B, SV), [])

    def test_each_difference_is_named(self):
        bad = rt_services.message_problems(sent_row(service=rt_stand.THIRD), self.got, self.receipt, A, B, SV)
        self.assertEqual(bad, [f"A's core holds it in service '{rt_stand.THIRD}', not {SV}"])
        bad = rt_services.message_problems(sent_row(), dict(self.got, service=rt_stand.THIRD), self.receipt, A, B, SV)
        self.assertEqual(bad, [f"B's core holds it in service '{rt_stand.THIRD}', not {SV}"])
        bad = rt_services.message_problems(sent_row(**{"from": "QQ9AAA1"}), self.got, self.receipt, A, B, SV)
        self.assertEqual(bad, [f"A's core sent it from 'QQ9AAA1', not {A}"])
        bad = rt_services.message_problems(sent_row(receipted=False, receipt=None), self.got, self.receipt, A, B, SV)
        self.assertEqual(bad, [f"A's core has it receipted False by None, not by {B}"])
        bad = rt_services.message_problems(sent_row(), self.got, dict(self.receipt, service=rt_stand.THIRD), A, B, SV)
        self.assertEqual(bad, [f"B's receipt out is in service '{rt_stand.THIRD}', not {SV}"])
        bad = rt_services.message_problems(sent_row(), None, None, A, B, SV)
        self.assertEqual(bad, ["B's core has no in row for it", f"B's receipt out is in service None, not {SV}"])


if __name__ == "__main__":
    unittest.main()
