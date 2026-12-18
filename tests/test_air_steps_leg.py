"""tools/air_steps_leg.py: choice 6's bench key, PTT line and first on-air step, on a stand-in station.

  python3 -I tests/test_air_steps_leg.py

No station. The station is tests/test_step0_keyed.py's BenchIO (the core's steps rows, the step sessions, gale-key's
status), with the first on-air step added. FirstOnGaleKey answers the first on-air step's prepare with
tools/gale_key.py's own Service (the ON_AIR_ENABLED marker written): a gale-key that offered the step again would
fail the leg.
"""
import json
import os
import shutil
import subprocess
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from station_fixture import example_tree  # noqa: E402
EXAMPLE = example_tree()
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "tools"))
sys.path.insert(0, HERE)

import air_steps_leg as al  # noqa: E402
import test_gale_key as tgk  # noqa: E402
import test_step0_keyed as t0  # noqa: E402


class AirIO(t0.BenchIO):
    """BenchIO with the first on-air step: its row, its prepare and its key, and gale-key's last key timestamp."""

    def __init__(self, recorded=True, offered_again=False, first_done_after=True, head=False):
        super().__init__()
        self.gk = dict(t0.GOOD_GK, last_key_ns=10)
        self.rows["first_on_air"] = {"ok": recorded, "why": "" if recorded else "not recorded",
                                     "attested": "agent" if recorded else None}
        if head:
            self.rows["bench"] = {"ok": False, "applies": False, "why": "not on the 857Draws unit"}
        self.offered_again, self.first_done_after = offered_again, first_done_after
        self.first_reply = {"ok": True, "step": "first_on_air", "exit": 0, "keyed": True, "keyed_s": 5.2,
                            "unkey": "sent"}

    def first_prepare(self, service):
        if self.rows["first_on_air"]["ok"] and not self.offered_again:
            return {"ok": False, "error": "gale-key: the first on-air key is already recorded on this station"}
        return {"ok": True, "prepare_id": "SP-9",
                "confirm": {"kind": "step", "step": "first_on_air", "service": service, "phrase": "ON AIR"}}

    def bench_session(self):
        io, bench = self, super().bench_session()

        class S:
            def prepare(self, step, service):
                if step != "first_on_air":
                    return bench.prepare(step, service)
                io.calls.append({"cmd": "step_prepare", "step": step, "service": service})
                return io.first_prepare(service)

            def confirm(self, pid, answer):
                if pid != "SP-9":
                    rep = bench.confirm(pid, answer)
                else:
                    io.calls.append({"cmd": "step_confirm", "prepare_id": pid, "answer": answer})
                    rep = io.first_reply
                    if io.first_done_after:
                        io.rows["first_on_air"] = {"ok": True, "why": "", "attested": "agent"}
                if rep.get("keyed"):
                    io.gk = dict(io.gk, last_key_ns=io.gk["last_key_ns"] + 1)
                return rep

            def cancel(self, pid):
                return bench.cancel(pid)

            def close(self):
                pass
        return S()

    def made(self):
        return [(c["cmd"], c.get("step") or c.get("answer")) for c in self.calls if c["cmd"].startswith("step_")]


def side(io, **kw):
    out = t0.Out()
    rc = al.station_side(io, facts_fn=lambda **_kw: t0.facts(sdr=None, **kw)(), out=out)
    return rc, out.text()


class StationSide(unittest.TestCase):
    def test_bench_ptt_line_then_the_recorded_first_step_refused_and_nothing_keyed(self):
        io = AirIO(recorded=True)
        rc, out = side(io)
        self.assertEqual(rc, 0, out)
        self.assertEqual(io.made(), [("step_prepare", "bench"), ("step_confirm", "y"), ("step_prepare", "ptt_line"),
                                     ("step_confirm", "IT KEYED"), ("step_prepare", "first_on_air")])
        self.assertIn("PASS first on air: recorded, and offered again it is refused", out)
        self.assertIn("PASS first on air: nothing keyed", out)
        self.assertIn("done: bench, PTT line, first on air (recorded, refused again)", out)

    def test_a_first_step_offered_again_fails_and_is_cancelled_unanswered(self):
        io = AirIO(recorded=True, offered_again=True)
        rc, out = side(io)
        self.assertEqual(rc, 1, out)
        self.assertIn("offered again on a station where it is recorded", out)
        self.assertEqual(io.made()[-2:], [("step_prepare", "first_on_air"), ("step_cancel", None)])

    def test_a_refusal_for_another_reason_fails(self):
        io = AirIO(recorded=True)
        io.first_prepare = lambda service: {"ok": False, "error": "a step is under way"}
        rc, out = side(io)
        self.assertEqual(rc, 1, out)
        self.assertIn("not as recorded already", out)

    def test_a_key_while_refused_fails(self):
        io = AirIO(recorded=True)
        first = io.first_prepare

        def keyed(service):
            io.gk = dict(io.gk, last_key_ns=io.gk["last_key_ns"] + 1)
            return first(service)
        io.first_prepare = keyed
        rc, out = side(io)
        self.assertEqual(rc, 1, out)
        self.assertIn("last key timestamp 11 before and 12 after", out)

    def test_not_recorded_the_step_is_walked_into_the_dummy_load(self):
        io = AirIO(recorded=False)
        rc, out = side(io)
        self.assertEqual(rc, 0, out)
        self.assertEqual(io.made()[-2:], [("step_prepare", "first_on_air"), ("step_confirm", "ON AIR")])
        self.assertIn("PASS pre dummy load", out)
        self.assertIn("PASS first on air: the core's steps reads it done", out)
        self.assertIn("first on air (walked)", out)

    def test_a_walked_step_the_core_does_not_record_fails(self):
        io = AirIO(recorded=False, first_done_after=False)
        rc, out = side(io)
        self.assertEqual(rc, 1, out)
        self.assertIn("does not read the first on-air step done", out)

    def test_a_first_key_that_does_not_end_clean_fails_and_unkeys(self):
        io = AirIO(recorded=False)
        io.first_reply = dict(io.first_reply, unkey="not sent", exit=1)
        rc, out = side(io)
        self.assertEqual(rc, 1, out)
        self.assertEqual(io.unkeys, 1)

    def test_no_dummy_load_refuses_before_any_key(self):
        io = AirIO(recorded=False)
        io.dummy_ok = False
        rc, out = side(io)
        self.assertEqual(rc, 2, out)
        self.assertEqual(io.made(), [])

    def tables(self, opted):
        """A services directory with one table per name in opted, each opted in (keying.step0_bench), from the
        tests' fixture table; facts_fn reads it through step0_keyed.station_facts, as the leg does on a station."""
        d = t0.scratch()
        self.addCleanup(shutil.rmtree, d, True)
        svc = os.path.join(d, "services")
        os.makedirs(svc, mode=0o755)
        os.chmod(svc, 0o755)
        with open(os.path.join(ROOT, "tests", "fixtures", "services", "amateur.json")) as f:
            fixture = json.load(f)
        for name in opted:
            table = dict(json.loads(json.dumps(fixture)), service=name)
            table["keying"]["step0_bench"] = True
            with open(os.path.join(svc, name + ".json"), "w") as f:
                json.dump(table, f)
            os.chmod(os.path.join(svc, name + ".json"), 0o644)
        s0 = t0.s0
        return lambda **kw: s0.station_facts(os.path.join(EXAMPLE, "plans", "radios.json"), svc,
                                             owner_uid=os.getuid(), **kw)

    def test_no_service_or_two_opted_in_is_refused_and_nothing_keys(self):
        for opted in ((), ("bench-a", "bench-b")):
            with self.subTest(opted=opted):
                io = AirIO()
                out = t0.Out()
                rc = al.station_side(io, facts_fn=self.tables(opted), out=out)
                self.assertEqual(rc, 2, out.text())
                self.assertIn("keying.step0_bench", out.text())
                self.assertEqual(io.made(), [])

    def test_the_one_service_opted_in_is_the_one_used(self):
        io = AirIO(recorded=False)
        io.bench_prepare["confirm"]["service"] = "bench-a"  # the core prepares in the service it is asked for
        out = t0.Out()
        rc = al.station_side(io, facts_fn=self.tables(("bench-a",)), out=out)
        self.assertEqual(rc, 0, out.text())
        prepares = [c for c in io.calls if c.get("cmd") == "step_prepare" and "service" in c]
        self.assertTrue(prepares)
        self.assertEqual({c["service"] for c in prepares}, {"bench-a"})

    def test_a_radio_head_is_not_applicable(self):
        io = AirIO(head=True)
        rc, out = side(io)
        self.assertEqual(rc, al.NOT_APPLICABLE, out)
        self.assertIn("not run: not on the 857Draws unit", out)
        self.assertEqual(io.made(), [])

    def test_the_refusal_words_are_gale_key_s(self):
        with open(os.path.join(ROOT, "tools", "gale_key.py"), encoding="utf-8") as f:
            self.assertIn(f'raise Refused("{al.RECORDED}")', f.read())
        import gale_key
        self.assertEqual(gale_key.PHRASES["first"], al.FIRST_PHRASE)


class FirstOnGaleKey(tgk.InProcess):
    """The first on-air step's prepare answered by tools/gale_key.py's Service, its markers written as on a station
    that keys on air; gale-key's status is the Service's own."""

    def test_gale_key_refuses_the_recorded_step_and_nothing_keys(self):
        self.enable_air()
        io = AirIO(recorded=True)
        svc = self.s

        def prepare(service):
            rep = self.h({"cmd": "prepare", "kind": "first", "service": service, "channel": "TEST1A", "tone": 1000,
                          "tone_s": 5, "control": "local", "final": True, "claim": tgk.CLAIM})
            return rep if rep.get("ok") else {"ok": False, "error": rep.get("reason")}
        io.first_prepare = prepare
        io.gale_key_status = svc.status
        lines = []
        al.first_recorded(io, {"service": "amateur"}, lines.append)
        out = "\n".join(lines)
        self.assertIn(f"PASS first on air: recorded, and offered again it is refused: {al.RECORDED}", out)
        self.assertIn("PASS first on air: nothing keyed", out)
        self.assertNotIn("key-up", self.events())


class Saga(unittest.TestCase):
    def test_each_station_over_ssh_a_head_not_run_and_the_exit(self):
        seen = []

        def ssh(argv, **kw):
            seen.append(argv)
            st = argv[5]
            if st == "har":
                return subprocess.CompletedProcess(argv, al.NOT_APPLICABLE, "not run: not on the 857Draws unit\n", "")
            return subprocess.CompletedProcess(argv, 0, "the bench key and first on-air step: exit 0: done\n", "")
        lines = []
        rc = al.run(side=lambda st, out: al.on_station(st, run=ssh, out=out), out=lines.append)
        self.assertEqual(rc, 0, lines)
        self.assertEqual([a[-1] for a in seen], ["cd ~/greybeard-ale && python3 -I tools/air_steps_leg.py station"] * 2)
        self.assertIn("har: not run: the steps do not apply there", lines)
        self.assertIn("PASS gangleri: the bench key, the PTT line and the first on-air step", lines)

    def test_a_failing_station_fails_and_none_applying_fails(self):
        lines = []
        self.assertEqual(al.run(side=lambda st, out: 1 if st == "gangleri" else al.NOT_APPLICABLE, out=lines.append), 1)
        self.assertEqual(al.run(side=lambda st, out: al.NOT_APPLICABLE, out=lines.append), 1)
        self.assertIn("FAIL the steps applied on no station: nothing was walked", lines)
        self.assertEqual(al.run(side=lambda st, out: 3 if st == "gangleri" else al.NOT_APPLICABLE, out=lines.append), 3)


if __name__ == "__main__":
    unittest.main()
