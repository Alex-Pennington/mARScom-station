# SPDX-License-Identifier: GPL-3.0-or-later
"""Acceptance at the network, link controller and physical interfaces."""
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_gale_rx as rx
import test_gale_key as key
import rt_stand


class ControllerLayers(rx.AleLinkBase):
    def test_network_reaches_physical_only_through_link_controller(self):
        # 187-721D hierarchy, 141B App D figure D-1. The same peer that
        # can hand down an opaque message cannot order the physical layer.
        self.start(until=lambda: self.radio.freq == rx.NET_HZ)
        client = self.client(13)
        payload = b"\x00opaque\xff"
        client.send(payload, ttl=30)
        self.assertEqual(client.read(timeout=30), {"type": rx.sis.S_MANAGEMENT_MSG_INDICATION, "data": payload})
        order, = self.keys()
        report, = self.keyer.radio_answers
        self.assertTrue(order["claim"])
        self.assertEqual((order["claim"], order["service"], order["channel"]),
                         (report["claim"], rx.SVC_A, "N1"))
        self.assertEqual(report["dial_hz"], self.radio.freq)
        self.assertEqual(order["wav_sha256"], hashlib.sha256(b"RIFF fake burst " + payload).hexdigest())
        self.assert_no_frequency([("network status", json.dumps(self.status()))])

        # Replay the actual order at gale-key's peer gate as the core.
        physical = key.ControllerOnly()
        self.addCleanup(physical.doCleanups)
        physical.setUp()
        self.addCleanup(physical.tearDown)
        direct = physical.service_with_peer(f"0::{rx.CORE_CGROUP}\n")
        denied = direct.handle(order, os.getuid(), os.getpid())
        self.assertIn("orders come from the station controller only", denied["reason"])
        self.assertNotIn("key-up", physical.events())

    def competing_links(self, priority_b, expected):
        # Keep arrival order, claim kind and peers fixed. Only B's table changes.
        a, b = rx.SVC_A, rx.SVC_B
        table = rx.service_table(b, **dict(rx.SERVICES[b], operator=priority_b))
        table["radio"]["waveforms"] = ["110a", "ale"]
        rx.write(str(Path(self.services, b + ".json")), json.dumps(table), 0o644)
        rx.write(self.core_plan, rx.plan_rows((*rx.BASE_ROWS, ("B1", rx.PARK_HZ, b))))
        self.go()
        held = self.ask({"cmd": "claim", "service": a, "kind": "operator"})
        self.assertTrue(held["granted"], held)
        wanted = {}
        for service, channel, peer in ((a, "N1", "TEST2"), (b, "B1", "TEST3")):
            reply = self.ask({"cmd": "claim", "kind": "operator", "service": service,
                              "channel": channel, "to": peer})
            self.assertTrue(reply["ok"] and not reply["granted"], reply)
            wanted[service] = (peer, reply["claim"])
        self.assertTrue(self.ask({"cmd": "release", "claim": held["claim"]})["released"])
        # Moving the radio from one service to the other restarts ale-link.
        def links():
            return rx.ask_unix(self.sock, {"cmd": "status"}, timeout=15)["linked"]

        for service in expected:
            self.wait(links, "a competing link establishes", timeout=20)
            link, = links()
            self.assertEqual((link["service"], link["to"], link["claim"]), (service, *wanted[service]))
            if service == expected[-1]:
                break
            self.assertTrue(self.ask({"cmd": "release", "claim": link["claim"]})["ok"])
            self.wait(lambda: link["claim"] not in [x["claim"] for x in links()],
                      "the released link ends")
        self.assertEqual([s.split()[1] for s in self.ale_lines() if s.startswith("LINK ")],
                         [wanted[svc][0] for svc in expected])

    def test_later_higher_priority_service_links_first(self):
        self.competing_links(90, (rx.SVC_B, rx.SVC_A))

    def test_earlier_higher_priority_service_links_first(self):
        self.competing_links(50, (rx.SVC_A, rx.SVC_B))


class RelayStand(unittest.TestCase):
    def test_receiver_has_its_own_core_and_hears_only_the_relay_stream(self):
        a, b = rt_stand.STATIONS
        c = rt_stand.RELAY_DEST
        self.assertEqual(rt_stand.station_ports(c) & set(rt_stand.PORTS), {b["rtp"], b["rtp"] + 1})
        for service in rt_stand.SERVICES:
            self.assertEqual(len({rt_stand.address(x, service) for x in (a, b, c)}), 3)
        with tempfile.TemporaryDirectory() as root:
            units = rt_stand.Units("relaytest", {}, root)
            receiver = rt_stand.Station(c, root, a, "core", root, root, units, arq_audio=True)
            try:
                receiver.build()
                self.assertIn(str(c["api"]), receiver.core_argv)
                self.assertIn(receiver.live_sock, receiver.live_argv)
                self.assertIn(b["group"], receiver.live_argv)
                self.assertNotIn(a["group"], receiver.live_argv)
            finally:
                receiver.close()


def load_tests(loader, suite, pattern):
    # Reuse the controller fixture without rerunning its inherited suite.
    tests = loader.loadTestsFromTestCase(RelayStand)
    tests.addTests(ControllerLayers(name) for name in ControllerLayers.__dict__ if name.startswith("test_"))
    return tests


if __name__ == "__main__":
    unittest.main()
