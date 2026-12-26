"""tools/rlsu_leg.py: stage 6's station step, its derived values, its verdicts, the station's switch and its restore.

  python3 -I tests/test_rlsu_leg.py

No station and no ssh: the switch's own station script runs here against a scratch HOME with a fake sudo and pgrep.
"""
from contextlib import ExitStack
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "tools"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from station_fixture import CONFIG, example_tree, isolate_station_files  # noqa: E402
EXAMPLE = example_tree()

import rlsu_leg as rl  # noqa: E402

A, B = "STA1A", "STA2B"   # stand-in addresses, never a station's


def table(labels):
    return json.dumps({"version": 1, "service": "amateur", "channels": [{"label": x, "mode": "USB", "dial_hz": 1}
                                                                        for x in labels]}).encode()


# No unit test reaches a real station: from some computers Gangleri and Har answer ssh. A stand-in ssh and scp are
# first on PATH for this whole file, and a test that reaches one with no stand-in of its own fails, on each computer.
NO_STATION = tempfile.TemporaryDirectory(prefix="no-station-", dir=os.environ.get("TMPDIR") or None)
for _tool in ("ssh", "scp"):
    with open(os.path.join(NO_STATION.name, _tool), "w") as _fh:
        _fh.write('#!/bin/sh\nprintf "%.120s\\n" "$*" >>"${0%/*}/calls"\nexit 255\n')
    os.chmod(os.path.join(NO_STATION.name, _tool), 0o755)
os.environ["PATH"] = NO_STATION.name + os.pathsep + os.environ.get("PATH", "")
_run_test = unittest.TestCase.run


def _no_station(test):
    calls = os.path.join(NO_STATION.name, "calls")
    if os.path.exists(calls):
        with open(calls) as fh:
            got = fh.read()
        os.remove(calls)
        test.fail("this test called ssh or scp with no stand-in of its own:\n" + got)


def _run_guarded(test, result=None):
    test.addCleanup(_no_station, test)  # registered first, so it runs after the test's own cleanups
    return _run_test(test, result)


unittest.TestCase.run = _run_guarded


class NoStationGuard(unittest.TestCase):
    def test_ssh_and_scp_are_the_stand_ins(self):
        for tool in ("ssh", "scp"):
            self.assertEqual(shutil.which(tool), os.path.join(NO_STATION.name, tool))

    def test_a_call_fails_the_test_that_made_it(self):
        subprocess.run(["ssh", "gangleri", "true"])
        with self.assertRaisesRegex(AssertionError, "gangleri"):
            _no_station(self)

def setUpModule():
    config = mock.patch("deploy_station.station_config", return_value=CONFIG)
    config.start()
    unittest.addModuleCleanup(config.stop)


class Values(unittest.TestCase):
    def setUp(self):
        isolate_station_files(self)

    def test_addresses_go_in_sorted_station_order_from_one(self):
        self.assertEqual(rl.address_map({"har": B, "gangleri": A}), {A: 1, B: 2})

    def test_an_address_rlsu_cannot_take_or_a_shared_one_is_refused(self):
        with self.assertRaisesRegex(rl.Refused, "har: its address"):
            rl.address_map({"gangleri": A, "har": "sta-2"})
        with self.assertRaisesRegex(rl.Refused, "share one address"):
            rl.address_map({"gangleri": A, "har": A})

    def test_the_channel_index_is_its_place_in_the_table_of_record(self):
        sets = {st: {"channels/amateur.json": table(["C1", "C2", "C3"])} for st in ("gangleri", "har")}
        self.assertEqual(rl.channel_index(sets, "amateur", {"gangleri": "C3", "har": "C3"}), 2)

    def test_preflight_requires_both_modems_and_a_shared_calling_channel(self):
        import station_read
        with mock.patch.object(station_read, "deploy_check", return_value=0), \
                mock.patch.object(station_read, "record_state", return_value=False), \
                mock.patch.object(rl, "map_programs", side_effect=rl.Refused("missing ale-link")):
            lines = []
            self.assertEqual(station_read.ready(["rlsu"], out=lines.append), 2)
            self.assertIn("missing ale-link", lines[0])
        for flag in ("ale_2g", "ale_3g"):
            obj = json.loads(table(["C1"]))
            obj["channels"][0][flag] = False
            with self.assertRaisesRegex(rl.Refused, "both 2G and 3G"):
                rl.channel_index({"har": {"channels/amateur.json": json.dumps(obj)}}, "amateur", {"har": "C1"})

    def test_first_call_requires_fresh_2g_evidence_and_releases_even_on_failure(self):
        import ale_leg
        caller, called = rl.PAIR
        for fresh in (True, False):
            requests = []
            def ctl(st, req):
                requests.append(req)
                if req["cmd"] == "claim":
                    return {"ok": True, "claim": "C", "granted": True}
                if req["cmd"] == "release":
                    return {"ok": True}
                linked = any(r["cmd"] == "claim" for r in requests)
                e = {"claim": "C", "generation": "2g", "role": "called" if st == called else "caller",
                     "result": "linked", "to": A if st == called else B}
                return {"ale": {"generations": ["2g", "3g"], "service": "amateur",
                                "last": [e] if linked or not fresh else []},
                        "radios": [{"transmit": True, "radioChannel": "C1"}]}
            with mock.patch.object(ale_leg, "ctl", ctl):
                self.assertEqual(rl.prove_2g(caller, called, {s: s for s in rl.PAIR}, {caller: A, called: B},
                                             lambda line: None, cap_s=0.1), fresh)
            self.assertEqual([r["generation"] for r in requests if r["cmd"] == "claim"], ["2g"])
            self.assertIn({"cmd": "release", "claim": "C"}, requests)

    def test_the_channel_refusals_name_what_is_missing(self):
        sets = {st: {"channels/amateur.json": table(["C1", "C2"])} for st in ("gangleri", "har")}
        for labels, why in (({"gangleri": "C1", "har": "C2"}, "not on one channel"),
                            ({"gangleri": "C1", "har": None}, "har: its controller's status names no channel"),
                            ({"gangleri": "C9", "har": "C9"}, "not in the bare file channels/amateur.json")):
            with self.assertRaisesRegex(rl.Refused, why):
                rl.channel_index(sets, "amateur", labels)
        with self.assertRaisesRegex(rl.Refused, "har: no bare file channels/amateur.json"):
            rl.channel_index({"gangleri": sets["gangleri"], "har": {}}, "amateur", {"gangleri": "C1", "har": "C1"})
        moved = {"gangleri": {"channels/amateur.json": table(["C1", "C2"])}, "har": {"channels/amateur.json": table(["C2", "C1"])}}
        with self.assertRaisesRegex(rl.Refused, "place differs"):
            rl.channel_index(moved, "amateur", {"gangleri": "C1", "har": "C1"})

    def test_busy_is_the_measured_noise_plus_the_median_margin(self):
        rows = [{"floor_db": 30.0, "busy_db": 4.0}, {"floor_db": 32.0, "busy_db": 3.0}, {"floor_db": 40.0, "busy_db": 4.0}]
        self.assertEqual(rl.busy_dbfs(-46.7, rows), -42.7)
        self.assertAlmostEqual(rl.LSB_DBFS, 90.309, places=3)

    def test_busy_with_no_margin_known_or_out_of_range_is_refused(self):
        with self.assertRaisesRegex(rl.Refused, "no busy margin known"):
            rl.busy_dbfs(-46.7, [])
        with self.assertRaisesRegex(rl.Refused, "outside"):
            rl.busy_dbfs(-2.0, [{"floor_db": 30.0, "busy_db": 4.0}])

    def test_the_noise_is_a_low_percentile_of_the_blocks_so_a_far_burst_is_ignored(self):
        quiet = [-46.7 + (i % 5) * 0.2 for i in range(100)]
        burst = [-33.9] * 25
        self.assertEqual(rl.noise_dbfs(quiet + burst), -46.7)
        with self.assertRaisesRegex(rl.Refused, "could not be measured: 49 blocks"):
            rl.noise_dbfs([-46.7] * 49)
        with self.assertRaisesRegex(rl.Refused, "could not be measured: 0 blocks"):
            rl.noise_dbfs(None)

    def test_a_floor_fed_by_own_key_audio_does_not_set_the_threshold_under_the_noise(self):
        # Choice 6, 2026-12-04: Har's receive audio read -46.7 dBFS on a quiet channel and -57.2 dBFS while its own PTT
        # was on (not digital silence, so ale-link's level detector did not skip it). ale-link's floor followed the
        # key down: every far frame read a floor of 33.2-33.5 dB over one LSB squared. The threshold taken from that
        # floor, -52.9 dBFS, sat under every 40 ms block of the quiet channel, so ale_rlsu.py never read it clear.
        sets = {st: {"channels/amateur.json": table(["C1", "C2"])} for st in ("gangleri", "har")}
        own_key = [{"floor_db": f, "busy_db": 4.0} for f in (33.2, 33.4, 33.5, 33.3, 40.7)]
        status = {"radios": [{"transmit": True, "radioChannel": "C2"}],
                  "ale": {"rx_level": own_key, "last": [{"role": "called", "answer_play_ms": 90}]}}
        quiet = [-46.7 + (i % 9 - 4) * 0.25 for i in range(125)]
        noise = rl.noise_dbfs(quiet)
        values, _ = rl.derive(sets, "amateur", {"gangleri": A, "har": B}, {"gangleri": status, "har": status},
                              {"gangleri": -36.0, "har": noise})
        busy = float(values["har"]["ale-rlsu-busy-dbfs"])
        self.assertGreater(busy, max(quiet), "the quiet channel must read clear in every block")
        self.assertEqual(busy, round(noise + 4.0, 1))
        self.assertEqual(values["gangleri"]["ale-rlsu-busy-dbfs"], "-32")

    def test_the_order_lead_is_the_median_answer_order_to_audio_rounded_up(self):
        last = [{"role": "called", "answer_play_ms": 100.2},
                {"role": "called", "answer_gate_ms": 20, "answer_send_ms": 30, "answer_ptt_ms": 40, "answer_play_ms": 50.1},
                {"role": "called", "answer_play_ms": 120.4},
                {"role": "caller", "answer_play_ms": 5.0}]
        self.assertEqual(rl.order_lead_ms(last), 121)

    def test_an_order_lead_not_measured_or_too_long_is_refused(self):
        with self.assertRaisesRegex(rl.Refused, "no order lead measured"):
            rl.order_lead_ms([{"role": "called", "answer_tx_ms": 5}])
        with self.assertRaisesRegex(rl.Refused, "over ale_rlsu.py's 252 ms for a radio head"):
            rl.order_lead_ms([{"role": "called", "answer_play_ms": 252.5}])
        self.assertEqual(rl.order_lead_ms([{"role": "called", "answer_play_ms": 251.5}]), 252)

    def test_the_order_lead_bound_follows_from_the_window_and_is_one_value(self):
        import ale_rlsu
        # The reply is ordered once the 800 ms traffic listen is heard to within one 40 ms read block, and its audio
        # must start by 1,012 ms (920 ms +10%): the lead can be at most 1,012 - 760 ms.
        want = round((ale_rlsu.REPLY_MAX_S - (ale_rlsu.TRAFFIC_LISTEN_S - ale_rlsu.BW0_READ_BLOCK_S)) * 1000, 3)
        self.assertEqual(ale_rlsu.ORDER_LEAD_MAX_MS, want)
        self.assertEqual(want, 252.0)
        self.assertEqual(rl.ORDER_LEAD_MAX_MS, ale_rlsu.ORDER_LEAD_MAX_MS)
        self.assertEqual(rl.REPLY_MAX_MS, round(ale_rlsu.REPLY_MAX_S * 1000))

    def test_ale_rlsu_takes_a_lead_past_the_bound_only_with_a_prepared_reply(self):
        import ale_rlsu
        for lead, prepared, ok in ((0, False, True), (252, False, True), (252.1, False, False), (288, False, False),
                                   (288, True, True), (-1, True, False), (float("nan"), True, False),
                                   (float("inf"), True, False)):
            with self.subTest(lead=lead, prepared=prepared):
                self.assertIs(ale_rlsu.order_lead_valid(lead, prepared), ok)

    def test_ale_rlsu_refuses_a_radio_head_s_lead_past_the_bound_at_start(self):
        with tempfile.TemporaryDirectory() as d:
            base = [sys.executable, "-I", os.path.join(ROOT, "tools", "ale_rlsu.py"), "--self", A,
                    "--addresses", os.path.join(d, "none.json"), "--decoder", "x", "--generator", "x", "--group", "x",
                    "--clock-file", os.path.join(d, "clock.json"), "--tx-dir", d, "--port", "1", "--rtp-port", "1",
                    "--channel", "0", "--busy-dbfs", "-50"]
            for extra, refused in ((["--order-lead-ms", "288"], True), (["--order-lead-ms", "252"], False),
                                   (["--order-lead-ms", "288", "--prepare-reply"], False)):
                with self.subTest(extra=extra):
                    p = subprocess.run(base + extra, capture_output=True, text=True, timeout=20)
                    self.assertEqual(p.returncode, 2, p.stderr)
                    # Past the argument check it stops at the missing address table, never at the order lead.
                    self.assertEqual("order lead" in p.stderr, refused, p.stderr)
                    self.assertEqual("ale-rlsu:" in p.stderr, not refused, p.stderr)

    def test_a_radio_head_s_reply_starts_inside_its_window_only_within_the_bound(self):
        import ale_rlsu

        class Clock:
            now = 0.0

            def time(self):
                return self.now

            def monotonic(self):
                return self.now

        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "addresses.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump({A: 1, B: 2}, f)
            clock, real = Clock(), ale_rlsu.time
            ale_rlsu.time = clock
            try:
                for lead in (0, 100, 160, 200, 250, 252, 253, 288, 352):
                    with self.subTest(lead=lead):
                        args = type("Args", (), {"addresses": path, "self": B, "order_lead_ms": lead,
                                                 "prepare_reply": False, "channel": 0, "idle_s": 30,
                                                 "rate": 48000, "busy_dbfs": -46.0})()
                        ep = ale_rlsu.Endpoint(args)
                        seen = []

                        def tx(peer, state, arguments, ep=ep, seen=seen):
                            seen.append(("tx", clock.now))
                            ep.attempt = None

                        def fail(peer, reason, ep=ep, seen=seen):
                            seen.append(("fail", reason))
                            ep.attempt = None

                        ep.tx, ep.fail = tx, fail
                        end = 1000.0
                        ep.attempt = {"peer": A, "role": "called", "phase": "answer", "call_end": end,
                                      "until": end + ale_rlsu.REPLY_MAX_S}
                        # Best case: complete quiet decoder blocks from the call's end finalize the listen.
                        ep.clock = lambda sample: end + sample / args.rate
                        block = round(ale_rlsu.BW0_READ_BLOCK_S * args.rate)
                        for k in range(2400):  # 0.5 ms steps to 1.2 s
                            sample = k * (args.rate // 2000)
                            clock.now = ep.clock(sample)
                            if sample and sample % block == 0:
                                ep.receive({"end_sample": sample, "samples": block, "level_dbfs": -50.0})
                            ep.tick()
                            if seen:
                                break
                        self.assertEqual(len(seen), 1, seen)
                        if lead <= ale_rlsu.ORDER_LEAD_MAX_MS:
                            self.assertEqual(seen[0][0], "tx", seen)
                            start = seen[0][1] + lead / 1000 - end
                            self.assertTrue(ale_rlsu.REPLY_MIN_S <= start <= ale_rlsu.REPLY_MAX_S, start)
                        else:
                            self.assertEqual(seen[0], ("fail", "RLSU reply can no longer start inside its response window"))
            finally:
                ale_rlsu.time = real

    def test_derive_takes_a_radio_head_s_long_lead_now_its_reply_is_prepared(self):
        # This run's leads (2026-12-04): gale-key's order to its player start 285-329 ms, median 288; the radio head's
        # send 5 + PTT 246 + play 101 = 352 ms. Both reply prepared (ale_ctl.py start), so neither lead is bounded.
        sets = {st: {"channels/amateur.json": table(["C1", "C2"])} for st in ("gangleri", "har")}
        level = [{"floor_db": 30.0, "busy_db": 4.0}]
        key = {"radios": [{"transmit": True, "radioChannel": "C2"}],
               "ale": {"rx_level": level, "last": [{"role": "called", "answer_play_ms": x} for x in (287.2, 286.1, 329.3)]}}
        head = {"radios": [{"transmit": True, "radioChannel": "C2"}], "unit_ssh": {},
                "ale": {"rx_level": level, "last": [{"role": "called", "answer_send_ms": 5.0, "answer_ptt_ms": 246.0,
                                                     "answer_play_ms": x} for x in (101.0, 101.0, 101.0)]}}
        fast = dict(head, ale=dict(head["ale"], last=[{"role": "called", "answer_send_ms": 5.0, "answer_ptt_ms": 40.0,
                                                       "answer_play_ms": 101.0}]))
        noise = {"gangleri": -36.0, "har": -46.7}
        values, _ = rl.derive(sets, "amateur", {"gangleri": A, "har": B}, {"gangleri": key, "har": fast}, noise)
        self.assertEqual((values["gangleri"]["ale-rlsu-order-lead-ms"], values["har"]["ale-rlsu-order-lead-ms"]),
                         ("288", "146"))
        values, _ = rl.derive(sets, "amateur", {"gangleri": A, "har": B}, {"gangleri": key, "har": head}, noise)
        self.assertEqual(values["har"]["ale-rlsu-order-lead-ms"], "352")
        with self.assertRaisesRegex(rl.Refused, "over ale_rlsu.py's 252 ms"):
            rl.order_lead_ms(head["ale"]["last"], head=True)  # a reply ordered after the listen keeps its bound

    def test_the_programs_come_from_each_station_s_map(self):
        for st in ("gangleri", "har"):
            got = rl.map_programs(st, EXAMPLE)
            self.assertTrue(got["ale-rlsu-generator"].endswith("/ale3g-gen"), got)
            self.assertTrue(got["ale-rlsu-decoder"].endswith("/ale3g-decode"), got)

    def test_derive_gives_each_station_the_six_keys(self):
        sets = {st: {"channels/amateur.json": table(["C1", "C2"])} for st in ("gangleri", "har")}
        status = {"radios": [{"transmit": True, "radioChannel": "C2"}],
                  "ale": {"rx_level": [{"floor_db": 30.0, "busy_db": 4.0}], "last": [{"role": "called", "answer_play_ms": 90}]}}
        noise = {"gangleri": -36.0, "har": -46.7}
        values, amap = rl.derive(sets, "amateur", {"gangleri": A, "har": B}, {"gangleri": status, "har": status}, noise)
        self.assertEqual(amap, {A: 1, B: 2})
        for st in ("gangleri", "har"):
            self.assertEqual(set(values[st]), set(rl.KEYS))
            self.assertEqual(values[st]["ale-rlsu-channel"], "1")
            self.assertEqual(values[st]["ale-rlsu-order-lead-ms"], "90")
        self.assertEqual((values["gangleri"]["ale-rlsu-busy-dbfs"], values["har"]["ale-rlsu-busy-dbfs"]),
                         ("-32", "-42.7"))
        with self.assertRaisesRegex(rl.Refused, "^gangleri: no busy margin known"):
            rl.derive(sets, "amateur", {"gangleri": A, "har": B},
                      {"gangleri": dict(status, ale={"last": status["ale"]["last"]}), "har": status}, noise)


class AlePrecondition(unittest.TestCase):
    def setUp(self):
        isolate_station_files(self)  # main() reads the station maps; only the examples exist in a checkout

    def run_step(self, missing=None, station="har", still_missing=False, outcomes=None):
        import ale_leg as al
        sets = {st: {"channels/amateur.json": table(["C1"])} for st in rl.PAIR}
        env = {"GALE_RT_SERVICE": "amateur", "GALE_RT_GANGLERI_ADDR": A, "GALE_RT_HAR_ADDR": B}

        def status(st, gaps):
            ale = {"generations": ["2g"], "rx_level": [{"busy_db": 5}],
                   "last": [{"role": "called", "answer_play_ms": 90}]}
            if st == station and gaps:
                ale.update(gaps)
            return {"radios": [{"transmit": True, "radioChannel": "C1"}], "ale": ale}

        reads = [status(st, missing) for st in rl.PAIR]
        if missing:
            reads.extend(status(st, missing if still_missing else None) for st in rl.PAIR)
        with ExitStack() as stack:
            def patch(*args, **kwargs):
                return stack.enter_context(mock.patch(*args, **kwargs))

            patch("station_read.record_state", return_value=False)
            patch("station_read.install_of", return_value={})
            patch("fresh_station.read_bare", return_value=sets)
            patch("fresh_station.t2_env", return_value=env)
            patch("agent_walk.StationIO", side_effect=[mock.Mock(), mock.Mock()])
            patch("agent_walk.learn_values")
            patch("rlsu_leg.REPO", stack.enter_context(tempfile.TemporaryDirectory()))
            patch("ale_leg.WATCH", al.WATCH)
            patch("ale_leg.ctl", side_effect=reads)
            patch("rlsu_leg.quiet_noise", return_value=dict.fromkeys(rl.PAIR, -45))
            patch("ale_leg.grant_answer", return_value=0)
            self.call = patch("ale_leg.end_key_link", return_value=(0, True), side_effect=outcomes)
            patch("rlsu_leg.links_clear", return_value=True)
            self.off = patch("rlsu_leg.ale_off_verify", return_value=(True, "off"))
            patch("rlsu_leg.write_state")
            self.walk = patch("rlsu_leg.walk", return_value=0)
            log = patch("builtins.print")
            rc = rl.main([])
            self.log = "\n".join(c.args[0] for c in log.call_args_list)
            return rc

    def test_empty_levels_walk_ale_both_ways_and_use_new_measurements(self):
        self.assertEqual(self.run_step({"rx_level": [], "last": []}), 0, self.log)
        self.assertIn("RLSU precondition: ALE", self.log)
        self.assertEqual([c.args[:2] for c in self.call.call_args_list], [rl.PAIR[::-1], rl.PAIR])
        self.assertEqual(self.off.call_count, 2)
        for values in self.walk.call_args.args[2].values():
            self.assertEqual(values["ale-rlsu-busy-dbfs"], "-40")
            self.assertEqual(values["ale-rlsu-order-lead-ms"], "90")

    def test_link_quality_repeats_only_the_missed_direction(self):
        outcomes = [(0, True), (0, None), (0, True)]
        self.assertEqual(self.run_step({"last": []}, outcomes=outcomes), 0, self.log)
        self.assertEqual([c.args[:2] for c in self.call.call_args_list], [rl.PAIR[::-1], rl.PAIR, rl.PAIR])
        self.assertEqual(self.call.call_args_list[1], self.call.call_args_list[2])
        self.assertEqual(self.off.call_count, 3)
        self.walk.assert_called_once()

    def test_exhausted_link_quality_names_missing_values_and_attempts(self):
        outcomes = [(0, True)] + [(0, None)] * 3
        self.assertEqual(self.run_step({"last": [], "rx_level": []}, still_missing=True, outcomes=outcomes), 2, self.log)
        self.assertEqual(self.call.call_count, 4)
        self.assertIn("har: no order lead measured", self.log)
        self.assertIn("har: no busy margin known", self.log)
        self.assertIn("LINK QUALITY", self.log)
        for n in range(1, 4):
            self.assertIn(f"gangleri to har attempt {n}/3", self.log)
        self.walk.assert_not_called()

    def test_exhausted_link_quality_with_complete_reread_proceeds(self):
        outcomes = [(0, None)] * 3 + [(0, True)]
        self.assertEqual(self.run_step({"last": []}, outcomes=outcomes), 0, self.log)
        self.assertEqual(self.call.call_count, 4)
        self.walk.assert_called_once()

    def test_failed_call_refuses_immediately_and_turns_answers_off(self):
        self.assertEqual(self.run_step({"last": []}, outcomes=[(1, False)]), 2, self.log)
        self.assertIn("har: ALE call failed", self.log)
        self.assertNotIn("LINK QUALITY", self.log)
        self.call.assert_called_once()
        self.off.assert_called_once()
        self.walk.assert_not_called()

    def test_missing_order_lead_alone_walks_once(self):
        self.assertEqual(self.run_step({"last": [{"role": "called", "answer_tx_ms": 5}]}), 0, self.log)
        self.assertEqual(self.call.call_count, 2)
        self.walk.assert_called_once()

    def test_missing_busy_margin_alone_walks_once(self):
        self.assertEqual(self.run_step({"rx_level": [{"floor_db": 30}]}, station="gangleri"), 0, self.log)
        self.assertEqual(self.call.call_count, 2)
        self.walk.assert_called_once()

    def test_still_missing_order_lead_refuses_after_ale(self):
        self.assertEqual(self.run_step({"last": []}, still_missing=True), 2, self.log)
        self.assertIn("har: no order lead measured: status.ale.last", self.log)
        self.assertEqual(self.call.call_count, 2)
        self.walk.assert_not_called()

    def test_still_empty_refuses_after_ale(self):
        self.assertEqual(self.run_step({"rx_level": []}, still_missing=True), 2, self.log)
        self.assertIn("har: no busy margin known: status.ale.rx_level is empty after", self.log)
        self.call.assert_called()
        self.walk.assert_not_called()

    def test_filled_levels_skip_ale(self):
        self.assertEqual(self.run_step(), 0, self.log)
        self.call.assert_not_called()
        self.walk.assert_called_once()


class StepFiles(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="rlsu-state.", dir=os.environ.get("TMPDIR") or None)
        self.addCleanup(shutil.rmtree, self.d, True)

    def test_the_derived_files_go_in_the_step_s_own_folder_private(self):
        vals = {k: "v" for k in rl.KEYS}
        paths = rl.write_state(self.d, "har", vals, {A: 1, B: 2})
        self.assertEqual([os.path.relpath(p, self.d) for p in paths], ["har/ale-rlsu.conf", "har/ale-rlsu-addresses.json"])
        for p in paths:
            self.assertEqual(stat.S_IMODE(os.stat(p).st_mode), 0o600)
        with open(paths[0]) as f:
            text = f.read()
        for k in rl.KEYS:
            self.assertIn(f"\n{k} = v\n", text)
        with self.assertRaisesRegex(rl.Refused, "not a local folder"):
            rl.write_state("saga:/nowhere", "har", vals, {})

    def test_the_step_s_folder_is_not_in_the_bare_files(self):
        import fresh_station as fs
        self.assertNotEqual(os.path.commonpath([rl.STATE_DIR, fs.DEFAULT_BARE]), fs.DEFAULT_BARE)
        self.assertNotEqual(os.path.commonpath([rl.STATE_DIR, fs.DEFAULT_BARE]), rl.STATE_DIR)

    def test_a_fresh_after_a_stage_6_run_finds_no_file_without_a_place(self):
        """Choice 6, 2026-12-04: the stage 6 step wrote its derived files into the bare files, and the next --fresh
        refused at its bare check: "rlsu/ale-rlsu.conf has no place: no bare line in the map names it"."""
        import fresh_station as fs
        bare, state = os.path.join(self.d, "station-bare-files"), os.path.join(self.d, "rlsu-leg")
        for st in rl.PAIR:
            os.makedirs(os.path.join(bare, st))
            with open(os.path.join(bare, st, "core.argv"), "w") as f:
                f.write("/usr/bin/appliance-core\n")
        m = {"entries": []}
        before = fs.read_bare(bare)
        main = __import__("inspect").getsource(rl.main)
        self.assertIn("write_state(a.state_dir, st, v, amap)", main)
        self.assertNotIn("a.bare_from, st, v", main)
        for st in rl.PAIR:
            rl.write_state(state, st, {k: "v" for k in rl.KEYS}, {A: 1, B: 2})
        after = fs.read_bare(bare)
        self.assertEqual(after, before)
        for st in rl.PAIR:
            with self.assertRaises(fs.Refused) as cm:   # the minimal set lacks the real files; only the place matters
                fs.validate(st, m, after, lambda repo, src: b"")
            self.assertNotIn("has no place", str(cm.exception))


class Verdict(unittest.TestCase):
    SINCE = "2026-12-03T10:00:00.000Z"

    def rows(self, protocol="rlsu", reply=920.0, at="2026-12-03T10:00:05.000Z"):
        return ([{"role": "caller", "result": "linked", "protocol": protocol, "at": at}],
                [{"role": "called", "result": "linked", "protocol": protocol, "reply_ms": reply, "at": at}])

    def test_rlsu_on_both_inside_the_window_passes(self):
        ok, ev = rl.rlsu_verdict(*self.rows(), self.SINCE)
        self.assertTrue(ok, ev)
        self.assertIn("responding controller measured 920.0 ms against 828-1012 ms", ev)

    def test_the_window_ends_are_in_and_past_them_fails(self):
        for ms, good in ((828, True), (1012, True), (827.9, False), (1012.1, False)):
            self.assertEqual(rl.rlsu_verdict(*self.rows(reply=ms), self.SINCE)[0], good, ms)

    def test_a_missing_outcome_protocol_or_timing_fails(self):
        self.assertFalse(rl.rlsu_verdict(*self.rows(protocol="2g"), self.SINCE)[0])
        self.assertFalse(rl.rlsu_verdict(*self.rows(reply=None), self.SINCE)[0])
        self.assertFalse(rl.rlsu_verdict([], self.rows()[1], self.SINCE)[0])
        old = self.rows(at="2026-12-03T09:59:59.000Z")
        ok, ev = rl.rlsu_verdict(*old, self.SINCE)
        self.assertFalse(ok)
        self.assertIn("the caller's controller has no new linked outcome", ev)

    def test_the_step_lines(self):
        self.assertEqual([rl.step_line(x) for x in (0, 1, 2, 3)],
                         ["exit 0", "exit 1", "refused (exit 2)", "driver error (exit 3)"])


FAKE_SUDO = "#!/bin/sh\necho \"$*\" >> \"$HOME/sudo.calls\"\nexit 0\n"
# pgrep -f PATTERN: the fake answers from $HOME/running (one pattern per line, as the switch asks)
FAKE_PGREP = "#!/bin/sh\ngrep -qxF -- \"$2\" \"$HOME/running\" 2>/dev/null\n"


class StationSwitch(unittest.TestCase):
    """The switch's station script (SWITCH_PY), run here as ssh would run it there, with a fake sudo and pgrep."""

    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="rlsu-home.", dir=os.environ.get("TMPDIR") or None)
        self.addCleanup(shutil.rmtree, self.home, True)
        b = os.path.join(self.home, "bin")
        os.makedirs(b)
        systemctl = FAKE_SUDO.replace("exit 0", 'cat "$HOME/unit"')
        for n, t in (("sudo", FAKE_SUDO), ("pgrep", FAKE_PGREP), ("systemctl", systemctl)):
            with open(os.path.join(b, n), "w") as f:
                f.write(t)
            os.chmod(os.path.join(b, n), 0o755)
        self.private = os.path.join(self.home, ".local/share/greybeard-ale/private/rx-sched")
        os.makedirs(self.private)
        self.conf = os.path.join(self.private, rl.CONF)
        self.original = b"# the station's own\nale-link = /x/ale-link\nale-rlsu-channel = 9\ns5066-air = radio\n"
        with open(self.conf, "wb") as f:
            f.write(self.original)
        self.running([])
        self.unit("inactive")

    def unit(self, state, start=1):
        with open(os.path.join(self.home, "unit"), "w") as f:
            f.write(f"ActiveState={state}\nActiveEnterTimestampMonotonic={start}\n")

    def running(self, pats):
        with open(os.path.join(self.home, "running"), "w") as f:
            f.write("".join(p + "\n" for p in pats))

    def run_switch(self, argv, input, capture_output, text, timeout):
        env = dict(os.environ, HOME=self.home, PATH=os.path.join(self.home, "bin") + os.pathsep + os.environ["PATH"])
        args = json.loads(__import__("base64").b64decode(input.split('b64decode("', 1)[1].split('"', 1)[0]))
        args["wait_s"] = 2
        script = input.replace(input.split('b64decode("', 1)[1].split('"', 1)[0],
                               __import__("base64").b64encode(json.dumps(args).encode()).decode())
        if hasattr(self, "scan_state"):
            script = """from unittest.mock import patch
mock = patch("socket.socket").start().return_value.__enter__.return_value
mock.makefile.return_value.readline.return_value = %r
""" % json.dumps({"ok": True, "receivers": [{"reachable": True, "scanner": {"state": self.scan_state}}]}) + script
        return subprocess.run([sys.executable, "-I", "-"], input=script, capture_output=True, text=True, env=env, timeout=30)

    def scan_dir(self):
        d = os.path.join(self.home, "greybeard-ale", "local", "scan")
        os.makedirs(d, exist_ok=True)
        return d

    def switch_on(self):
        self.running(["ale_rlsu\\.py"])
        return rl.switch("har", "on", {k: "7" for k in rl.KEYS}, {A: 1}, run=self.run_switch)

    def test_the_restart_resets_the_start_limit_first_and_skips_the_opening_wwv_block(self):
        """#202 and the 2026-12-10 ruling: reset-failed before gale-rx's restart; the scanner's start skips WWV."""
        d = self.scan_dir()
        self.assertTrue(self.switch_on()["ok"])
        with open(os.path.join(self.home, "sudo.calls")) as f:
            calls = [ln.strip() for ln in f]
        self.assertIn("--user restart ale-scan.service", calls)
        self.assertEqual(calls[-2:], ["-n systemctl reset-failed gale-rx", "-n systemctl restart gale-rx"])
        with open(os.path.join(d, "wwv-defer-once")) as f:
            self.assertEqual(f.read(), "30 leg\n")

    def test_scanning_defers_without_restarting_the_scanner(self):
        self.unit("active")
        self.scan_state = "scan"
        d = self.scan_dir()
        self.assertTrue(self.switch_on()["ok"])
        with open(os.path.join(self.home, "sudo.calls")) as f:
            calls = f.read()
        self.assertNotIn("restart ale-scan.service", calls)
        self.assertIn("restart gale-rx", calls)
        self.assertTrue(os.path.isfile(os.path.join(d, "wwv-defer-leg")))
        self.assertFalse(os.path.exists(os.path.join(d, "wwv-defer-once")))

    def test_changed_launcher_restarts_even_while_scanning(self):
        self.unit("active")
        self.scan_state = "scan"
        self.scan_dir()
        scripts = os.path.join(self.home, "greybeard-ale", "scripts")
        os.makedirs(scripts)
        open(os.path.join(scripts, "ale_scan_gangleri.sh"), "w").close()
        self.assertTrue(self.switch_on()["ok"])
        with open(os.path.join(self.home, "sudo.calls")) as f:
            self.assertIn("--user restart ale-scan.service", f.read())

    def test_a_wwv_off_hold_is_left_alone_and_no_skip_is_written(self):
        self.unit("active")
        self.scan_state = "scan"
        d = self.scan_dir()
        with open(os.path.join(d, "wwv-off"), "w") as f:
            f.write("hold\n")
        self.assertTrue(self.switch_on()["ok"])
        self.assertFalse(os.path.exists(os.path.join(d, "wwv-defer-once")))
        self.assertFalse(os.path.exists(os.path.join(d, "wwv-defer-leg")))
        with open(os.path.join(d, "wwv-off")) as f:
            self.assertEqual(f.read(), "hold\n")

    def test_on_keeps_the_original_merges_the_keys_and_waits_for_rlsu(self):
        self.running(["ale_rlsu\\.py"])
        vals = {k: f"~/{k}" if k == "ale-rlsu-generator" else "7" for k in rl.KEYS}
        r = rl.switch("har", "on", vals, {A: 1}, run=self.run_switch)
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["original_sha"], hashlib.sha256(self.original).hexdigest())
        self.assertFalse(r["kept_backup"])
        with open(os.path.join(self.private, rl.BACKUP), "rb") as f:
            self.assertEqual(f.read(), self.original)
        with open(self.conf) as f:
            text = f.read()
        self.assertNotIn("ale-rlsu-channel = 9", text)
        self.assertIn("ale-link = /x/ale-link\n", text)
        self.assertIn(f"ale-rlsu-generator = {self.home}/ale-rlsu-generator\n", text)
        with open(os.path.join(self.private, rl.ADDR_FILE)) as f:
            self.assertEqual(json.load(f), {A: 1})
        with open(os.path.join(self.home, "sudo.calls")) as f:
            self.assertEqual(f.read(), "-n systemctl reset-failed gale-rx\n-n systemctl restart gale-rx\n")

    def test_on_where_rlsu_never_starts_fails_and_off_puts_it_back_byte_for_byte(self):
        r = rl.switch("har", "on", {k: "1" for k in rl.KEYS}, {A: 1}, run=self.run_switch)
        self.assertFalse(r["ok"])
        self.assertIn("not within 2 s", r["why"])
        self.running(["ale-link --self"])
        back = rl.switch("har", "off", run=self.run_switch)
        self.assertTrue(back["ok"], back)
        self.assertEqual(back["sha"], hashlib.sha256(self.original).hexdigest())
        with open(self.conf, "rb") as f:
            self.assertEqual(f.read(), self.original)
        self.assertFalse(os.path.exists(os.path.join(self.private, rl.BACKUP)))
        self.assertFalse(os.path.exists(os.path.join(self.private, rl.ADDR_FILE)))

    def test_an_earlier_run_s_copy_is_kept_as_the_original(self):
        with open(os.path.join(self.private, rl.BACKUP), "wb") as f:
            f.write(b"the real original\n")
        self.running(["ale_rlsu\\.py"])
        r = rl.switch("har", "on", {k: "1" for k in rl.KEYS}, {A: 1}, run=self.run_switch)
        self.assertTrue(r["kept_backup"])
        self.assertEqual(r["original_sha"], hashlib.sha256(b"the real original\n").hexdigest())

    def test_off_with_no_copy_passes_only_when_nothing_sets_rlsu(self):
        r = rl.switch("har", "off", run=self.run_switch)
        self.assertFalse(r["ok"], "the original sets ale-rlsu-channel")
        with open(self.conf, "wb") as f:
            f.write(b"ale-link = /x\n")
        self.assertTrue(rl.switch("har", "off", run=self.run_switch)["ok"])


FAKE_FEED = """import json, os, sys, time
with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "feed.argv"), "w") as f:
    json.dump(sys.argv[1:], f)
while True:
    sys.stdout.buffer.write(b"\\0\\0" * 1920)
    sys.stdout.buffer.flush()
    time.sleep(0.04)
"""
# The decoder: one level line per 40 ms block it reads, as ale3g-decode --bw0-stream 48000 --bw0-levels prints them.
FAKE_DECODER = """#!/usr/bin/env python3
import json, sys
assert sys.argv[1:] == ["--bw0-stream", "48000", "--bw0-levels"], sys.argv
n = 0
while sys.stdin.buffer.read(3840):
    n += 1
    print(json.dumps({"level_dbfs": -46.7 if n % 10 else -33.9, "end_sample": n * 1920, "samples": 1920}), flush=True)
"""


class NoiseMeasure(unittest.TestCase):
    """The receive noise's station script (MEASURE_PY), run here as ssh would run it there, with a fake /proc, feed
    and decoder."""

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="rlsu-noise.", dir=os.environ.get("TMPDIR") or None)
        self.addCleanup(shutil.rmtree, self.d, True)
        self.proc = os.path.join(self.d, "proc")
        self.tools = os.path.join(self.d, "tools")
        os.makedirs(self.tools)
        with open(os.path.join(self.tools, "live_110a.py"), "w") as f:
            f.write(FAKE_FEED)
        self.decoder = os.path.join(self.d, "ale3g-decode")
        with open(self.decoder, "w") as f:
            f.write(FAKE_DECODER)
        os.chmod(self.decoder, 0o755)
        self.wait = rl.NOISE_S
        rl.NOISE_S = 3  # 75 blocks at the fake feed's real-time pace, over NOISE_BLOCKS_MIN
        self.addCleanup(setattr, rl, "NOISE_S", self.wait)

    def process(self, pid, argv):
        os.makedirs(os.path.join(self.proc, str(pid)))
        with open(os.path.join(self.proc, str(pid), "cmdline"), "wb") as f:
            f.write(b"\0".join(x.encode() for x in argv) + b"\0")

    def run_local(self, argv, input, capture_output, text, timeout):
        self.assertEqual(argv[-3:], ["python3", "-I", "-"])
        return subprocess.run([sys.executable, "-I", "-"], input=input, capture_output=True, text=True, timeout=30)

    def files(self):
        return sorted(os.path.relpath(os.path.join(r, n), self.d) for r, _, ns in os.walk(self.d) for n in ns)

    def test_the_noise_is_read_on_ale_link_s_own_stream_and_nothing_else_is_written(self):
        feed = os.path.join(self.tools, "live_110a.py")
        self.process(10, ["/usr/bin/python3", "-I", feed, "cat", "--group", "G1", "--port", "1"])  # another reader
        self.process(11, ["bash", "-c", f"pgrep -af '{feed} cat --lag-file /p/ale-rx-lag.json'"])
        self.process(12, ["/usr/bin/python3", "-I", feed, "cat", "--group", "G2", "--port", "2", "--lag-file",
                          "/p/rx-sched/ale-rx-lag.json", "--iface", "I2"])
        before = self.files()
        noise = rl.measure_noise("har", self.decoder, run=self.run_local, proc=self.proc)
        self.assertEqual(noise, -46.7)
        with open(os.path.join(self.tools, "feed.argv")) as f:
            self.assertEqual(json.load(f), ["cat", "--group", "G2", "--port", "2", "--iface", "I2"])
        self.assertEqual(self.files(), sorted(before + ["tools/feed.argv"]))  # the fake's own note, nothing more

    def test_no_feed_or_no_decoder_is_refused_naming_it(self):
        with self.assertRaisesRegex(rl.Refused, "live stream feed is not running"):
            rl.measure_noise("har", self.decoder, run=self.run_local, proc=self.proc)
        self.process(12, ["/usr/bin/python3", "-I", os.path.join(self.tools, "live_110a.py"), "cat", "--group", "G2",
                          "--port", "2", "--lag-file", "/p/ale-rx-lag.json"])
        with self.assertRaisesRegex(rl.Refused, "decoder is not installed"):
            rl.measure_noise("har", os.path.join(self.d, "nowhere"), run=self.run_local, proc=self.proc)

    def test_no_answer_from_the_station_is_refused(self):
        def silent(argv, **k):
            return subprocess.CompletedProcess(argv, 255, "", "ssh: connect refused")
        with self.assertRaisesRegex(rl.Refused, "no answer from the station"):
            rl.measure_noise("har", self.decoder, run=silent)

    def test_answers_go_off_on_both_before_either_is_measured(self):
        seen = []
        ios = {st: Walk.IO(st) for st in rl.PAIR}

        def measure(st, decoder):
            seen.append((st, decoder, [io.asked[:] for io in ios.values()]))
            return {"gangleri": -36.0, "har": -46.7}[st]
        got = rl.quiet_noise(ios, {"gangleri": "/g/dec", "har": "/h/dec"}, print, measure=measure)
        self.assertEqual(got, {"gangleri": -36.0, "har": -46.7})
        self.assertEqual([s[:2] for s in seen], [("gangleri", "/g/dec"), ("har", "/h/dec")])
        self.assertEqual(seen[0][2], [["ale", "steps"], ["ale", "steps"]])
        ios["har"] = Walk.IO("har", off_ok=False)
        with self.assertRaisesRegex(rl.Refused, "^har: ALE answers could not be set off"):
            rl.quiet_noise(ios, {"gangleri": "/g/dec", "har": "/h/dec"}, print, measure=measure)

        def refused(st, decoder):
            raise rl.Refused("the receive noise could not be read: x")
        with self.assertRaisesRegex(rl.Refused, "^gangleri: the receive noise could not be read: x"):
            rl.quiet_noise({st: Walk.IO(st) for st in rl.PAIR}, {"gangleri": "/g", "har": "/h"}, print, measure=refused)


class Walk(unittest.TestCase):
    """walk(): both on, both directions, ALE answers off, both back, whatever happened."""

    class IO:
        def __init__(self, station, off_ok=True):
            self.station, self.off_ok, self.asked = station, off_ok, []

        def api(self, req):
            self.asked.append(req.get("mode") or req["cmd"])
            if req["cmd"] == "standing_off":
                return {"ok": True, "on": False}
            row = {"ok": not self.off_ok, "applies": True, "granted": [] if self.off_ok else ["svc"]}
            return {"ok": True, "steps": {"ale_answer": row}}

    def test_off_waits_for_last_service_even_when_row_is_not_ok(self):
        io = mock.Mock()
        io.api.side_effect = [{"ok": True, "on": False},
                              {"ok": True, "steps": {"ale_answer": {"ok": False, "applies": True, "granted": ["svc"]}}},
                              {"ok": True, "steps": {"ale_answer": {"ok": False, "applies": True, "granted": []}}}]
        self.assertEqual(rl.ale_off_verify(io), (True, "ALE answers OFF"))
        self.assertEqual(io.api.call_count, 3)

    def test_missing_grant_list_does_not_confirm_off(self):
        io = mock.Mock()
        io.api.side_effect = [{"ok": True, "on": False},
                              {"ok": True, "steps": {"ale_answer": {"ok": False, "applies": True}}}]
        self.assertFalse(rl.ale_off_verify(io)[0])

    def setUp(self):
        import ale_leg
        self.ready = ale_leg.arq_ready_line
        ale_leg.arq_ready_line = lambda *a: True
        self.addCleanup(setattr, ale_leg, "arq_ready_line", self.ready)
        self.nodes = rl.nodes_ready
        rl.nodes_ready = lambda ios: True
        self.addCleanup(setattr, rl, "nodes_ready", self.nodes)
        self.ios = {st: self.IO(st) for st in rl.PAIR}
        self.lines, self.calls = [], []

    def switcher(self, fail_on=None, sha_back="S"):
        def sw(st, op, values=None, amap=None):
            self.calls.append(f"{op} {st}")
            if op == "on":
                return {"ok": st != fail_on, "why": "x", "original_sha": "S"}
            return {"ok": True, "why": "y", "sha": sha_back}
        return sw

    def test_pass_both_ways_then_everything_back(self):
        ways = []
        rc = rl.walk(self.ios, {}, {st: {} for st in rl.PAIR}, {}, ".", out=self.lines.append,
                     switcher=self.switcher(), way=lambda c, d, *a: ways.append((c, d)) or 0)
        self.assertEqual(rc, 0, self.lines)
        self.assertEqual(ways, [("gangleri", "har"), ("har", "gangleri")])
        self.assertEqual(self.calls, ["on gangleri", "on har", "off gangleri", "off har"])
        self.assertEqual(self.ios["har"].asked, ["ale", "steps"])
        self.assertIn("PASS har: back on 2G ALE: y; gale-rx.conf as before, byte for byte", self.lines)

    def test_direction_rows_keep_setup_separate_from_delivery(self):
        def way(caller, called, ios, addrs, base, out):
            if caller == rl.PAIR[0]:
                out.setup(True)
                out("FAIL delivery")
            else:
                out("FAIL grant")
            return 1

        run = rl.mode_table.Run(str)
        with mock.patch.object(rl.mode_table, "active", run):
            self.assertEqual(rl.walk(self.ios, {}, {st: {} for st in rl.PAIR}, {}, ".",
                                     self.lines.append, self.switcher(), way), 1)
        self.assertEqual([(r["mode"], r["direction"], r["result"], r["cause"]) for r in run.rows],
                         [("rlsu", "A>B", "PASS", None), ("rlsu", "B>A", "FAIL", "FAIL grant")])

    def test_a_failed_switch_on_puts_back_the_one_already_changed(self):
        rc = rl.walk(self.ios, {}, {st: {} for st in rl.PAIR}, {}, ".", out=self.lines.append,
                     switcher=self.switcher(fail_on="har"), way=lambda *a: self.fail("no walk"))
        self.assertEqual(rc, 1)
        self.assertEqual(self.calls, ["on gangleri", "on har", "off gangleri", "off har"])

    def test_a_driver_error_mid_walk_still_restores_then_raises(self):
        def boom(*a):
            raise RuntimeError("tunnel")
        with self.assertRaises(RuntimeError):
            rl.walk(self.ios, {}, {st: {} for st in rl.PAIR}, {}, ".", out=self.lines.append,
                    switcher=self.switcher(), way=boom)
        self.assertEqual(self.calls[-2:], ["off gangleri", "off har"])

    def test_a_conf_not_back_byte_for_byte_or_answers_left_on_fail(self):
        rc = rl.walk(self.ios, {}, {st: {} for st in rl.PAIR}, {}, ".", out=self.lines.append,
                     switcher=self.switcher(sha_back="T"), way=lambda *a: 0)
        self.assertEqual(rc, 1)
        self.assertIn("FAIL gangleri: back on 2G ALE: y; gale-rx.conf NOT as before", self.lines)
        self.lines.clear()
        self.ios["har"] = self.IO("har", off_ok=False)
        rc = rl.walk(self.ios, {}, {st: {} for st in rl.PAIR}, {}, ".", out=self.lines.append,
                     switcher=self.switcher(), way=lambda *a: 0)
        self.assertEqual(rc, 1)
        self.assertIn("FAIL har: ALE answers still granted after standing_off", self.lines)


class LinkQuality(unittest.TestCase):
    """one_way (#190): an RLSU call that never linked is link quality only with the stations' evidence."""

    LQ = ("LINK QUALITY (to test on air, #190): har to gangleri: the RLSU call did not link and the called station logged "
          "no call: har keyed (the 857Draws unit logged PTT on for 1 send(s)); gangleri: its ALE controller measured no frame "
          "and logged no call")

    class Arq:
        events = []

        def __init__(self, *a, **k):
            pass

        def stop(self):
            self.events.append("stop")

        def close(self):
            self.events.append("close")

        def go(self):
            self.events.append("go")

    class Watch:
        def __init__(self, answer):
            self.answer = answer

        def judge(self, what, expected=1, kind="110a", **kw):
            return self.answer

    def one_way(self, answer, state="failed"):
        import ale_leg as al
        import agent_walk as aw
        keep = {k: getattr(al, k) for k in ("LinkSend", "traffic_ready", "watch_call")}
        keep_off = rl.ale_off_verify
        self.addCleanup(lambda: [setattr(al, k, v) for k, v in keep.items()])
        self.addCleanup(setattr, rl, "ale_off_verify", keep_off)
        rl.ale_off_verify = lambda io: (True, "")
        al.LinkSend = self.Arq
        al.traffic_ready = lambda *a, **k: True
        al.watch_call = lambda caller, called: self.Watch(answer)
        self.Arq.events = []
        calls = []

        def on_kiosk(io, fn):
            calls.append(1)
            if len(calls) == 1:
                return ["ALE ANSWER granted"], ["F8", "y"]
            return (state, "ALE call to X: failed: no response"), ["F8", "y"]
        keep_walk = aw.ale_steps_walk
        lines = []
        io = {st: type("IO", (), {"station": st})() for st in rl.PAIR}
        self.addCleanup(setattr, aw, "ale_steps_walk", keep_walk)
        base = tempfile.mkdtemp(dir=os.environ.get("TMPDIR"))
        self.addCleanup(shutil.rmtree, base, True)
        rc = rl.one_way("har", "gangleri", io, {"har": "A", "gangleri": "B"}, base, lines.append, on_kiosk=on_kiosk)
        return rc, lines, calls

    def test_an_unheard_call_with_evidence_is_logged_and_passes(self):
        run = rl.mode_table.Run(str)
        with mock.patch.object(rl.mode_table, "active", run):
            rc, lines, calls = self.one_way(self.LQ)
        self.assertEqual([(r["mode"], r["direction"], r["result"]) for r in run.rows],
                         [("rlsu", "B>A", "LINK QUALITY")])
        self.assertEqual(rc, 0, lines)
        self.assertIn(self.LQ, lines)
        self.assertFalse(any(x.startswith("FAIL") for x in lines), lines)
        self.assertEqual(len(calls), 2, "the call was the last act on the kiosks")
        self.assertEqual(self.Arq.events, ["stop", "close"])

    def test_an_unheard_call_without_evidence_still_fails(self):
        rc, lines, _ = self.one_way(None)
        self.assertEqual(rc, 1, lines)
        self.assertTrue(any(x.startswith("FAIL har: the RLSU call: BOOK: ALE call to") for x in lines), lines)
        self.assertFalse(any("LINK QUALITY" in x for x in lines), lines)


if __name__ == "__main__":
    unittest.main()
