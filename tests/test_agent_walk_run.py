#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""tools/agent_walk.py's masking of what it learns from a station's core, and the tiers' entry points.

  python3 -I tests/test_agent_walk_run.py

T2 and T3 have their own file, tests/test_agent_walk_tiers.py. Every call here is made up (Q prefixes
are never issued); no real call, frequency or serial is in this file.
"""
import contextlib
import io
import json
import shutil
import subprocess
import os
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "tools"))

import agent_walk as aw  # noqa: E402


def setUpModule():
    # Mocked checks must not wait on the outer gate's real host load.
    env = patch.dict(os.environ)
    env.start()
    unittest.addModuleCleanup(env.stop)
    os.environ.pop("GALE_UNIT_WORKERS", None)
    os.environ.pop("GALE_LOAD_LIMIT", None)
    # Mocked CLI calls exercise entry points without joining the host's test queue.
    scratch = tempfile.TemporaryDirectory()
    unittest.addModuleCleanup(scratch.cleanup)
    if hasattr(aw, "test_slot"):
        from pathlib import Path

        slot = patch.object(aw.test_slot, "slot_path", return_value=Path(scratch.name) / "test-slot.lock")
        slot.start()
        unittest.addModuleCleanup(slot.stop)
    for name in ("t0", "t1"):
        check = patch.object(aw.preflight, name)
        check.start()
        unittest.addModuleCleanup(check.stop)
    # Nor the host's port locks: a unit test never waits behind a live T0 or T1 run on this host.
    for name in ("T1_LOCK", "T0_E2E_LOCK"):
        if hasattr(aw, name):
            lock = patch.object(aw, name, os.path.join(scratch.name, f"{name.lower()}.lock"))
            lock.start()
            unittest.addModuleCleanup(lock.stop)


class Learned(unittest.TestCase):
    """The station's own call and its addresses are masked as exact strings, whatever their form."""

    # All letters, or letters then one digit at the end: forms the regexes do not catch.
    OWN, ADDR, PEER = "QQXRAY", "QQZULU", "QQBRAVO7"

    def setUp(self):
        aw.forget_learned()

    def tearDown(self):
        aw.forget_learned()

    def test_the_regexes_miss_these_forms(self):
        for v in (self.OWN, self.ADDR):
            self.assertEqual(aw.mask(f"Station call {v}"), f"Station call {v}")

    def test_learned_values_are_masked_exactly(self):
        self.assertEqual(aw.learn_values([self.OWN, self.ADDR, "QQ", "1234", "MARS STATION", "", "<call>"]), 2)
        self.assertEqual(aw.learned_count(), 2)
        self.assertEqual(aw.mask(f"Station call {self.OWN}"), "Station call <call>")
        self.assertEqual(aw.mask(f"{self.ADDR.lower()} > {self.OWN}-17"), "<call> > <call>-17")
        self.assertEqual(aw.mask(f"{self.OWN}S {self.OWN}"), f"{self.OWN}S <call>")  # whole tokens only
        self.assertEqual(aw.learn_values([self.OWN]), 0)

    def test_learn_json_reads_the_id_fields(self):
        aw.learn_json({"ok": True, "station": self.OWN, "name": "QQNAME"}, "status")
        aw.learn_json({"identities": [{"service": "mars", "addresses": [self.ADDR, "QQALT1"]}]}, "identity_get")
        aw.learn_json({"transmissions": [{"caller": self.PEER, "called": ["QQCALLED"], "channel": "PRAC-A"}]}, "word_feed")
        aw.learn_json({"entries": [{"name": "HAR", "call": "QQBOOK", "ale": "QQALE", "ri": "QQRI", "members": "QQM1;QQM2"}]},
                      "book_list")
        aw.learn_json({"items": ["QQGUARD"]}, "guard_list")
        aw.learn_json({"items": ["QQNOTCALL"]}, "parts_queue")
        out = aw.mask(" ".join((self.OWN, self.ADDR, "QQALT1", self.PEER, "QQCALLED", "QQBOOK", "QQALE", "QQRI", "QQM1",
                                "QQM2", "QQGUARD")))
        self.assertEqual(out, " ".join(["<call>"] * 11))
        for kept in ("QQNAME", "QQNOTCALL", "PRAC-A", "HAR", "mars"):
            self.assertEqual(aw.mask(kept), kept)

    def core(self, replies, fail=None):
        asked = []

        def call(req):
            asked.append(req["cmd"] + ("/" + req["service"] if "service" in req else ""))
            if req["cmd"] == fail:
                raise ConnectionRefusedError()
            return replies.get(req["cmd"], {"ok": False, "error": "unknown cmd"})
        return call, asked

    def test_learn_station_reads_each_service_log(self):
        call, asked = self.core({
            "status": {"ok": True, "station": self.OWN},
            "services_list": {"ok": True, "services": [{"service": "mars"}, {"service": "amateur"}]},
            "word_feed": {"ok": True, "transmissions": [{"caller": self.PEER, "called": [self.ADDR]}]},
        })
        got = aw.learn_station(call)
        self.assertIn("status", asked)
        self.assertIn("identity_get", asked)
        self.assertIn("word_feed/mars", asked)
        self.assertIn("word_feed/amateur", asked)
        self.assertEqual(got["learned"], 3)
        self.assertEqual(got["reads"], len(aw.LEARN_READS) + 2)
        self.assertEqual(got["refused"], 5)  # identity_get, book_list, guard_list, alias_list, heard: unknown here
        self.assertEqual(aw.mask(f"{self.OWN} {self.PEER} {self.ADDR}"), "<call> <call> <call>")

    def test_learn_station_fails_closed(self):
        call, _ = self.core({"status": {"ok": True, "station": self.OWN}}, fail="book_list")
        with self.assertRaises(aw.LearnError):
            aw.learn_station(call)
        call, _ = self.core({"status": {"ok": False, "error": "busy"}})
        with self.assertRaises(aw.LearnError):
            aw.learn_station(call)

    def test_only_an_address_form_is_learned(self):
        """MIL-STD-188-141B's Basic 38: A-Z, 0-9, @ and ?, at most 15, as the core sent it."""
        for v in ("QQXRAY", "QQ9", "QQ@@@", "QQ?", "QQABCDEFGHIJKLM", "9QQ"):
            with self.subTest(v=v):
                self.assertEqual(aw.learn_values([v]), 1)
        for v in ("identity_set", "cipher_install", "IDENTITY_SET", "qqxray2", "QqZULU", "QQ-ZULU", "QQ/P",
                  "QQ.ZULU", "QQABCDEFGHIJKLMN", "123456", "QQ"):
            with self.subTest(v=v):
                self.assertEqual(aw.learn_values([v]), 0)

    def test_the_core_s_no_address_placeholder_is_not_learned(self):
        """A modem decode's from and to are UNKNOWN (apps/gale-web/README.md:106): not an address."""
        aw.learn_json({"ok": True, "messages": [{"id": "DEC-0a1b2c3d4e5f", "from": "UNKNOWN", "to": "UNKNOWN"},
                                                {"id": "QQXRAY-1", "from": "QQXRAY", "to": "QQZULU"}]}, "list")
        self.assertEqual(aw.learned_count(), 2)
        self.assertEqual(aw.mask("list: unknown cmd, from UNKNOWN; QQXRAY > QQZULU"),
                         "list: unknown cmd, from UNKNOWN; <call> > <call>")
        self.assertEqual(aw.learn_values(["UNKNOWN", "unknown", "Unknown"]), 0)

    def test_command_names_under_a_learned_key_are_not_learned(self):
        """SETTINGS' settings_list action rows name the command they run under `call`."""
        aw.learn_json({"ok": True, "settings": [
            {"key": "service-calls", "group": "Station", "call": "identity_set"},
            {"key": "cipher", "group": "Station", "call": "cipher_install, cipher_remove"},
            {"key": "station", "group": "Station", "value": "QQXRAY", "call": "QQZULU"},
        ]}, "settings_list")
        self.assertEqual(aw.learned_count(), 1)
        self.assertEqual(aw.mask("identity_set cipher_install cipher_remove QQZULU"),
                         "identity_set cipher_install cipher_remove <call>")

    def test_a_call_with_a_suffix_teaches_its_address_part(self):
        aw.learn_json({"entries": [{"name": "QQBOOK", "call": "QQXRAY-1"}]}, "book_list")
        self.assertEqual(aw.learned_count(), 1)
        self.assertEqual(aw.mask("QQXRAY-1 and QQXRAY"), "<call>-1 and <call>")


class AleFrames(unittest.TestCase):
    """The stand's air records (tests/rt_stand.py AIR_APLAY): T1 2026-12-11 found no frame of A's, because gale-key
    kills the player at the audio's end (MIL-STD-188-141B 5.3.5.2) before the fake writes "end"."""

    def frames(self, rows, since=0.0):
        d = tempfile.mkdtemp()
        try:
            p = os.path.join(d, "aplay.jsonl")
            with open(p, "w") as f:
                f.write("".join(json.dumps(r) + "\n" for r in rows))
            return aw.ale_frames(p, since)
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_a_frame_killed_at_its_audio_end_ends_at_its_start_plus_its_seconds(self):
        got = self.frames([{"start": 10.0, "args": ["-q", "/x/ale-12-1.wav"], "seconds": 0.784},
                           {"start": 12.0, "args": ["-q", "/x/ale-12-2.wav"], "seconds": 0.392}])
        self.assertEqual([(a, round(b, 3)) for a, b in got], [(10.0, 10.784), (12.0, 12.392)])

    def test_a_logged_end_is_the_frame_s_end(self):
        got = self.frames([{"start": 10.0, "args": ["/x/ale-1-1.wav"], "seconds": 0.784}, {"end": 10.9, "seconds": 0.78}])
        self.assertEqual(got, [(10.0, 10.9)])

    def test_not_ale_too_early_or_no_length_is_no_frame(self):
        got = self.frames([{"start": 10.0, "args": ["/x/burst-1.wav"], "seconds": 1.0},
                           {"start": 1.0, "args": ["/x/ale-1-1.wav"], "seconds": 0.5},
                           {"start": 11.0, "args": ["/x/ale-1-2.wav"]}], since=5.0)
        self.assertEqual(got, [])


class Tiers(unittest.TestCase):
    """t0 and t1: the round-trip tiers' entry points (the runs themselves are the tiers)."""

    def main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = aw.main(list(argv))
        return rc, out.getvalue() + err.getvalue()

    def test_skip_station_tables_cli(self):
        with patch.object(aw.test_slot, "acquire"), patch.object(aw, "run_t1", return_value=0) as run:
            self.assertEqual(self.main("t1", "--skip-station-tables")[0], 0)
            self.assertTrue(run.call_args.kwargs["skip_station_tables"])

    def test_t1_refuses_once_naming_every_missing_input(self):
        import t1_inputs
        tmp = tempfile.mkdtemp(dir=os.environ.get("TMPDIR") or None)
        fake = FakeOps(tmp, npm_fails=True, fetch_fails=True, modem_fails=True)
        saved = (t1_inputs.Ops, t1_inputs.CACHE, t1_inputs.GALE_WEB, aw._check)
        ran = []
        t1_inputs.Ops = lambda out=print: fake
        t1_inputs.CACHE, t1_inputs.GALE_WEB = os.path.join(tmp, "cache"), os.path.join(tmp, "web")
        aw._check = lambda *a, **k: ran.append(a) or {}
        env = {k: os.environ.pop(k) for k in GIVEN_ENV if k in os.environ}
        try:
            rc, text = self.main("t1", "--summary-dir", os.path.join(tmp, "out"))
            self.assertEqual(rc, 2)
            self.assertEqual(text.count("REFUSED: T1:"), 1, "one message")
            self.assertIn("5 inputs could not be found or made", text)
            for name in (t1_inputs.N_DEPS, t1_inputs.N_BROWSER, t1_inputs.N_CORE, t1_inputs.N_SERVICES, t1_inputs.N_MODEM):
                self.assertIn(f"  - {name}: ", text)
            self.assertEqual(ran, [], "nothing ran")
            self.assertEqual(fake.calls.count("build_modem"), 1)
            rc, text = self.main("t1", "--bogus")
            self.assertEqual((rc, "unknown option --bogus" in text), (2, True))
            rc, text = self.main("t0", "--core", "x")
            self.assertEqual(rc, 2, "--core is t1's")
        finally:
            os.environ.update(env)
            t1_inputs.Ops, t1_inputs.CACHE, t1_inputs.GALE_WEB, aw._check = saved
            import shutil
            shutil.rmtree(tmp, ignore_errors=True)

    def test_t0_runs_what_is_there(self):
        for label, argv, cwd in aw.T0_CHECKS:
            self.assertTrue(os.path.isdir(cwd), label)
            script = next((a for a in argv if a.endswith((".mjs", ".py"))), None)
            if script:
                self.assertTrue(os.path.exists(os.path.join(cwd, script)), f"{label}: {script}")
        self.assertTrue(os.path.exists(os.path.join(aw.GALE_WEB, "playwright.roundtrip.config.ts")))

    def test_appa_tx_runs_in_t0_without_a_modem_and_in_t1_with_one(self):
        t0 = [argv for label, argv, _ in aw.T0_CHECKS if "test_appa_tx.py" in " ".join(argv)]
        self.assertEqual(t0, [[sys.executable, "-I", "tests/test_appa_tx.py"]])
        saved, calls = aw._check, []
        try:
            for code in ("pass", "fail"):
                aw._check = lambda label, argv, cwd, rundir, env=None, timeout=1800, code=code: calls.append(
                    (argv, env.get("APPA_TX_WORK"))) or {"label": label, "result": code, "seconds": 1.0,
                                                         "evidence": ["FAIL: the bytes back", "log: x"] if code == "fail" else []}
                s = aw._tier_summary("T1", "t")
                aw.run_appa_tx_phase(s, "/run/d", "/m/bin", out=lambda *_: None)
                self.assertEqual(s["phases"][0]["name"], "Appendix A transmit")
                self.assertEqual(s["phases"][0]["result"], code)
                self.assertEqual(calls[-1], ([sys.executable, "-I", "tests/test_appa_tx.py", "--modem-bin", "/m/bin"],
                                             "/run/d/appa-tx"))
                if code == "fail":
                    self.assertEqual(s["first_failure"]["phase"], "Appendix A transmit")
                    self.assertEqual(s["first_failure"]["reason"], "FAIL: the bytes back")
                else:
                    self.assertIsNone(s["first_failure"])
            s = aw._tier_summary("T1", "t")
            aw.run_appa_tx_phase(s, "/run/d", None, out=lambda *_: None)
            self.assertEqual(s["phases"][0]["result"], "skip", "--use-running makes no modem programs")
            self.assertEqual(len(calls), 2)
        finally:
            aw._check = saved

    def test_m110d_wid0_poor_runs_in_t1_on_its_modem_programs(self):
        saved, calls = aw._check, []
        try:
            for code in ("pass", "fail"):
                aw._check = lambda label, argv, cwd, rundir, env=None, timeout=1800, code=code: calls.append(argv) or {
                    "label": label, "result": code, "seconds": 1.0,
                    "evidence": ["FAIL seed 4: rc=0 wid=0 interleaver=long bits=4608 wrong=6", "log: x"]
                    if code == "fail" else []}
                s = aw._tier_summary("T1", "t")
                aw.run_m110d_wid0_phase(s, "/run/d", "/m/bin", out=lambda *_: None)
                self.assertEqual(s["phases"][0]["name"], "110D WID 0 on ITU Poor")
                self.assertEqual(s["phases"][0]["result"], code)
                self.assertEqual(calls[-1], [sys.executable, "-I", "tests/test_m110d_wid0_poor.py", "--modem-bin",
                                             "/m/bin", "--work", "/run/d/wid0-poor"])
                if code == "fail":
                    self.assertEqual(s["first_failure"]["phase"], "110D WID 0 on ITU Poor")
                    self.assertTrue(s["first_failure"]["reason"].startswith("FAIL seed 4"))
                else:
                    self.assertIsNone(s["first_failure"])
            s = aw._tier_summary("T1", "t")
            aw.run_m110d_wid0_phase(s, "/run/d", None, out=lambda *_: None)
            self.assertEqual(s["phases"][0]["result"], "skip", "--use-running makes no modem programs")
            self.assertEqual(len(calls), 2)
            self.assertTrue(os.path.exists(os.path.join(aw.REPO, "tests", "test_m110d_wid0_poor.py")))
        finally:
            aw._check = saved

    def test_t0_builds_dist_before_vitest(self):
        labels = [label for label, _, _ in aw.T0_CHECKS]
        build = next(i for i, x in enumerate(labels) if x.startswith("build: vite build"))
        vitest = next(i for i, x in enumerate(labels) if x.startswith("unit tests: vitest"))
        self.assertLess(build, vitest, "vitest's offline check reads dist/")
        self.assertEqual(aw.T0_CHECKS[build][1], ["npx", "vite", "build"])

    def test_t0_runs_the_service_names_check(self):
        self.assertIn(([sys.executable, "-I", "tests/test_no_service_names.py"], aw.REPO),
                      [(argv, cwd) for _, argv, cwd in aw.T0_CHECKS])

    def test_t0_runs_the_ste_check_and_it_never_fails_t0(self):
        steps = {label: (argv, cwd) for label, argv, cwd in aw.T0_CHECKS}
        self.assertIn(([sys.executable, "-I", "tests/test_ste_check.py"], aw.REPO), steps.values())
        self.assertEqual(steps[aw.T0_STE_LABEL], ([sys.executable, "-I", "tools/ste_check.py"], aw.REPO))
        with tempfile.TemporaryDirectory() as tmp:
            st = aw._check(aw.T0_STE_LABEL, steps[aw.T0_STE_LABEL][0], aw.REPO, tmp)
        self.assertEqual(st["result"], "pass", "warnings only")
        self.assertTrue(any(x.startswith("ste check en/new:") for x in st["evidence"]), st["evidence"])
        self.assertTrue(any(x.startswith("ste check ste/new:") for x in st["evidence"]), st["evidence"])

    def test_t0_runs_each_ui_audit_check_and_the_audit_tests(self):
        steps = [(argv, cwd) for _, argv, cwd in aw.T0_CHECKS]
        for n in ("vocab", "naming", "editable", "keymap", "simplecase"):
            self.assertIn(([sys.executable, "-I", f"tools/ui_audit/{n}.py", "--check"], aw.REPO), steps)
            self.assertTrue(os.path.exists(os.path.join(aw.REPO, "tools", "ui_audit", f"{n}.py")))
        tests = next(argv for label, argv, _ in aw.T0_CHECKS if label.startswith("ui audit tests"))
        self.assertEqual(tests[0], "bash")
        for t in tests[4:]:
            self.assertTrue(os.path.exists(os.path.join(aw.REPO, t)), t)
        self.assertEqual(len(tests[4:]), 5)

    def test_t0_runs_the_stub_e2e_specs_with_t1_s_browser(self):
        import t1_inputs
        real_resolve, real_check, calls = t1_inputs.resolve, aw._check, []
        tmp = tempfile.mkdtemp(dir=os.environ.get("TMPDIR") or None)
        try:
            t1_inputs.resolve = lambda *a, **kw: calls.append(("resolve", kw.get("use_running"))) or {
                "env": {"PLAYWRIGHT_BROWSERS_PATH": "/pw", "GALE_T1_BROWSER": "/pw/x"}}
            aw._check = lambda label, argv, cwd, rundir, env=None, timeout=1800: calls.append(
                (label, argv, cwd, env.get("PLAYWRIGHT_BROWSERS_PATH"), timeout)) or self.assertEqual(
                (env.get("GALE_TASK_WALK_CHECK"), env.get("TMPDIR")), ("1", os.path.join(aw.REPO, "local", "tmp"))) or {
                "label": label, "result": "pass", "seconds": 1.0, "evidence": []}
            st = aw.run_t0_e2e(tmp, out=lambda *_: None)
            self.assertEqual(st["result"], "pass")
            self.assertEqual(calls, [("resolve", True),
                                     (aw.T0_E2E, ["npx", "playwright", "test", "--output", os.path.join(tmp, "e2e")],
                                      aw.GALE_WEB, "/pw", aw.T0_E2E_TIMEOUT_S)])

            def missing(*a, **kw):
                raise t1_inputs.InputsMissing([("Playwright browser", "install failed")])
            t1_inputs.resolve = missing
            st = aw.run_t0_e2e(tmp, out=lambda *_: None)
            self.assertEqual((st["label"], st["result"]), (aw.T0_E2E, "fail"))
            self.assertIn("no Playwright browser", st["evidence"][0])
        finally:
            t1_inputs.resolve, aw._check = real_resolve, real_check
            shutil.rmtree(tmp, ignore_errors=True)

    def test_t0_runs_the_e2e_step_after_the_checks_and_its_failure_fails_t0(self):
        real_check, real_e2e, order = aw._check, aw.run_t0_e2e, []
        tmp = tempfile.mkdtemp(dir=os.environ.get("TMPDIR") or None)
        try:
            aw._check = lambda label, *a, **kw: order.append(label) or {"line": None, "kind": "check", "label": label,
                                                                        "result": "pass", "seconds": 0, "evidence": []}
            aw.run_t0_e2e = lambda rundir, out=None: order.append("e2e") or {
                "line": None, "kind": "check", "label": aw.T0_E2E, "result": "fail", "seconds": 1,
                "evidence": ["FAIL: w4-guide", "log: x"]}
            rc = aw.run_t0(summary_dir=os.path.join(tmp, "out"), out=lambda *_: None)
            self.assertEqual(rc, 1)
            self.assertEqual(order[-1], "e2e")
            self.assertCountEqual(order[:-1], [label for label, _, _ in aw.t0_plan()])
            with open(os.path.join(tmp, "out", "last.json")) as f:
                s = json.load(f)
            self.assertEqual(s["first_failure"]["step"], aw.T0_E2E)
            self.assertEqual([step["label"] for step in s["phases"][0]["steps"]][:-2],
                             [label for label, _, _ in aw.t0_plan()])
        finally:
            aw._check, aw.run_t0_e2e = real_check, real_e2e
            shutil.rmtree(tmp, ignore_errors=True)

    def test_t0_pool_width_and_standalone_defaults(self):
        plan = [("independent", [], ROOT)]
        for env, width in [({}, 4), ({"GALE_UNIT_WORKERS": "2"}, 2)]:
            with self.subTest(env=env), patch.dict(os.environ, env, clear=True), \
                    patch.object(aw, "ThreadPoolExecutor", wraps=aw.ThreadPoolExecutor) as pool, \
                    patch.object(os, "getloadavg", return_value=(0, 0, 0)) as load, \
                    patch.object(aw, "_check", return_value="done"):
                self.assertEqual(list(aw.t0_checks(plan, ".")), ["done"])
                pool.assert_called_once_with(max_workers=width)
                self.assertEqual(load.call_count, int(bool(env)))

    def test_t0_waits_between_build_and_vitest(self):
        clock, starts, lines = 0, [], []

        def sleep(seconds):
            nonlocal clock
            clock += seconds

        def check(label, *args, **kwargs):
            starts.append((label, clock))
            return label

        labels = ["build: vite build", "unit tests: vitest"]
        plan = [(label, [], ROOT) for label in labels]
        loads = [(0, 0, 0)] + [(2.5, 0, 0)] * 61 + [(2.4, 0, 0)]
        with patch.dict(os.environ, GALE_UNIT_WORKERS="1", GALE_LOAD_LIMIT="2.5"), \
                patch.object(os, "getloadavg", side_effect=loads), \
                patch.object(time, "monotonic", lambda: clock), patch.object(time, "sleep", sleep), \
                patch.object(aw, "_check", check):
            self.assertEqual(list(aw.t0_checks(plan, ".", aw.T0Settings(lines.append))), labels)
        self.assertEqual(starts, [(labels[0], 0), (labels[1], 61)])
        self.assertEqual(lines, ["waiting: load 2.50 >= 2.5"] * 2)

    def test_t0_checks_overlap_and_vitest_waits_for_build(self):
        independent_started = threading.Event()
        build_finished = threading.Event()

        def result(label):
            return {"line": None, "kind": "check", "label": label, "result": "pass", "seconds": 0, "evidence": []}

        def check(label, *args, **kwargs):
            if label == "build: vite build":
                self.assertTrue(independent_started.wait(2), "independent check must run during the build")
                build_finished.set()
            elif label == "unit tests: vitest":
                self.assertTrue(build_finished.is_set())
            else:
                independent_started.set()
            return result(label)

        labels = ["build: vite build", "unit tests: vitest", "independent"]
        plan = [(label, [], ROOT) for label in labels]
        with patch.dict(os.environ, GALE_UNIT_WORKERS="2"), patch.object(os, "getloadavg", return_value=(0, 0, 0)), \
                patch.object(aw.test_slot, "clean_commit", return_value=None), \
                tempfile.TemporaryDirectory() as summary_dir, patch.object(aw, "_check", check), \
                patch.object(aw, "t0_plan", return_value=plan), \
                patch.object(aw, "run_t0_e2e", return_value=result(aw.T0_E2E)):
            self.assertEqual(aw.run_t0(summary_dir, out=lambda *_: None), 0)

    def test_t0_and_t1_entry_points_hold_the_slot_for_the_suite(self):
        started = []

        @contextlib.contextmanager
        def slot(kind, tier, out):
            started.append((kind, tier))
            try:
                yield
            finally:
                started.append("released")

        def suite(*args, **kwargs):
            self.assertIn(started[-1], [("gate", "T0"), ("worker", "T1")])
            return 0

        import test_slot

        with patch.object(test_slot, "acquire", slot), patch.object(aw, "run_t0", suite), \
                patch.object(aw, "run_t1", suite):
            self.assertEqual(self.main("t0", "--slot", "gate")[0], 0)
            self.assertEqual(self.main("t1")[0], 0)
        self.assertEqual(started, [("gate", "T0"), "released", ("worker", "T1"), "released"])

    def test_station_lock_is_apart_from_the_test_slot(self):
        """Alex, 2026-12-11: a station run takes the station lock only, and goes while a bench run holds the slot."""
        with tempfile.TemporaryDirectory() as home:
            cli = [sys.executable, "-I", os.path.join(ROOT, "tools", "test_slot.py")]
            env = dict(os.environ, HOME=home, PATH=home)  # status must not run the host systemctl
            env.pop("GALE_STATION_LOCK", None)
            env.pop("GALE_STATION_LOCK_FD", None)
            bench = subprocess.Popen([*cli, "run", "gate", "bench", sys.executable, "-I", "-c",
                                      "import time; time.sleep(30)"], env=env)
            try:
                deadline = time.monotonic() + 5
                while "Holding" not in subprocess.run([*cli, "status"], env=env, capture_output=True,
                                                      text=True).stdout:
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.05)
                held = [*cli, "station-held"]
                r = subprocess.run([*cli, "station-run", "leg", *held], env=env, capture_output=True, text=True,
                                   timeout=10)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)   # ran at once, holding the station lock
                self.assertEqual(subprocess.run(held, env=env).returncode, 1)   # not held outside the run
            finally:
                bench.kill()
                bench.wait(timeout=5)

    def test_slot_priority_and_dead_queue_entries(self):
        with tempfile.TemporaryDirectory() as home:
            from pathlib import Path

            root = Path(home)
            cli = [sys.executable, "-I", os.path.join(ROOT, "tools", "test_slot.py")]
            env = dict(os.environ, HOME=home, PATH=home)  # status must not run the host systemctl
            acquired = root / "order"
            command = """
import pathlib, sys, time
with pathlib.Path(sys.argv[1]).open("a") as log:
    print(sys.argv[2], file=log)
if sys.argv[2] == "holder":
    time.sleep(30)
"""
            with contextlib.ExitStack() as runs:
                def start(kind, label):
                    log = runs.enter_context((root / f"{label}.log").open("w"))
                    process = subprocess.Popen(
                        [*cli, "run", kind, label, sys.executable, "-I", "-c", command,
                         str(acquired), label], env=env, stdout=log, stderr=log)
                    def cleanup():
                        if process.poll() is None:
                            process.kill()
                        process.wait(timeout=5)
                    runs.callback(cleanup)
                    return process

                def until(probe):
                    deadline = time.monotonic() + 5
                    while not probe():
                        self.assertLess(time.monotonic(), deadline)
                        time.sleep(0.02)

                def said(label, wording):
                    return wording in (root / f"{label}.log").read_text()

                held = start("worker", "holder")
                until(acquired.exists)
                low = start("worker", "lower")
                until(lambda: said("lower", "holder holder"))
                gate = start("gate", "gate")
                until(lambda: said("lower", "queued gate"))
                high = start("choice6", "full")
                until(lambda: said("lower", "queued full"))
                dead = start("choice6", "dead")
                until(lambda: said("dead", "queued full"))
                status = subprocess.check_output([*cli, "status"], env=env, text=True)
                self.assertIn("Holding: holder", status)
                self.assertIn("Waiting: gate", status)
                self.assertIn("since ", status)
                self.assertEqual(acquired.read_text().splitlines(), ["holder"])
                dead.kill()
                dead.wait(timeout=5)
                held.kill()
                held.wait(timeout=5)
                for process in (high, gate, low):
                    self.assertEqual(process.wait(timeout=5), 0)
                self.assertEqual(acquired.read_text().splitlines(), ["holder", "full", "gate", "lower"])
                self.assertEqual(subprocess.check_output([*cli, "status"], env=env, text=True).strip(), "Free")

    def test_t0_installs_first_on_a_fresh_tree(self):
        tmp = tempfile.mkdtemp(dir=os.environ.get("TMPDIR") or None)
        try:
            plan = aw.t0_plan(tmp)
            self.assertEqual(plan[0], (aw.T0_NPM_CI[0], ["npm", "ci"], tmp), "no node_modules: npm ci first")
            self.assertEqual(plan[1:], list(aw.T0_CHECKS))
            os.mkdir(os.path.join(tmp, "node_modules"))
            self.assertEqual(aw.t0_plan(tmp), list(aw.T0_CHECKS), "node_modules there: no install")
        finally:
            import shutil
            shutil.rmtree(tmp, ignore_errors=True)

    def test_a_tier_summary_keeps_the_one_before(self):
        tmp = tempfile.mkdtemp(dir=os.environ.get("TMPDIR") or None)
        try:
            for result in ("pass", "fail"):
                s = aw._tier_summary("T1", "x")
                s["phases"] = [{"name": "p", "result": result, "seconds": 0, "steps": []}]
                aw._tier_end(s, tmp, time.time(), lambda *_: None)
            with open(os.path.join(tmp, "last.json"), encoding="utf-8") as f:
                self.assertEqual(json.load(f)["result"], "fail")
            with open(os.path.join(tmp, "prev.json"), encoding="utf-8") as f:
                self.assertEqual(json.load(f)["result"], "pass")
            self.assertTrue(os.path.exists(os.path.join(tmp, "last.txt")))
        finally:
            import shutil
            shutil.rmtree(tmp, ignore_errors=True)

    def test_a_long_summary_shows_every_phase(self):
        s = aw._tier_summary("T1", "x")
        step = {"line": None, "kind": "step", "label": "a step", "result": "pass", "seconds": 0, "evidence": []}
        s["phases"] = [{"name": f"phase {i}", "result": "pass", "seconds": 0, "steps": [dict(step)] * 12} for i in range(4)]
        s["phases"].append({"name": "the stand", "result": "fail", "seconds": 0,
                            "steps": [dict(step), dict(step, result="fail", label="the failed one")]})
        s["result"] = "fail"
        text = aw.summary_text(s)
        self.assertLessEqual(len(text.splitlines()), 40)
        for name in ("phase 0", "phase 3", "FAIL the stand", "FAIL step  the failed one"):
            self.assertIn(name, text)


# A child that runs the stand phase with a stand whose up() starts three units of `sleep` and blocks,
# under agent_walk's own signal handling, as run_t1 runs it. The parent signals it mid-up.
STAND_CHILD = r"""
import os, sys, time
sys.path[:0] = [sys.argv[1] + "/tools", sys.argv[1] + "/tests"]
import agent_walk as aw
import rt_stand

class SleepStand:
    def __init__(self, *a, **k):
        self.root = sys.argv[3]
        self.logdir = os.path.join(sys.argv[3], "logs")
        os.makedirs(self.logdir, exist_ok=True)
        self.units = rt_stand.Units(sys.argv[2], {}, self.logdir)
        self.st = []
    def up(self):
        for k in ("a-core", "a-rx", "b-core"):
            self.units.start(k, ["/bin/sleep", "600"], self.logdir)
        open(os.path.join(self.logdir, "up"), "w").close()
        time.sleep(600)
    def close(self):
        self.units.stop_all()
    def remove(self):
        pass

rt_stand.Stand = SleepStand
summary = aw._tier_summary("T1", "x")
try:
    with aw.interrupts_raise():
        aw.run_stand_phase(summary, sys.argv[3], "/bin/true", sys.argv[3], out=lambda *_: None)
except aw._Interrupted:
    sys.exit(3)
sys.exit(0)
"""


class StandUnits(unittest.TestCase):
    """T1's controller stand never outlives its run: SIGTERM or SIGINT mid-run stops every unit."""

    def test_t1_and_status_stop_only_dead_owners(self):
        dead = ["gale-rt-2802798-40645-a-core.service", "gale-rt-2802798-40645-b-air.service"]
        live = "gale-rt-123-40645-a-core.service"
        names = dead + [live, "gale-rt-test-42-a-core.service"]
        real_run = subprocess.run

        def run(cmd, **kwargs):
            if cmd[0] != "systemctl":
                return real_run(cmd, **kwargs)
            if cmd[2] == "list-units":
                listing = "".join(f"{name} loaded activating start\n" for name in names)
                return subprocess.CompletedProcess(cmd, 0, listing)
            self.assertEqual(cmd[2], "stop")
            stopped.append(cmd[3])
            return subprocess.CompletedProcess(cmd, 0)

        with patch.object(subprocess, "run", run), patch.object(aw.test_slot, "pid_alive", lambda pid: pid != 2802798):
            for entry in ("t1", "status"):
                with self.subTest(entry=entry), tempfile.TemporaryDirectory() as tmp:
                    stopped, log = [], io.StringIO()
                    with redirect_stdout(log):
                        if entry == "status":
                            aw.test_slot.status()
                        else:
                            self._t1(tmp, stand=True, out=print, during=lambda: self.assertEqual(stopped, dead))
                    self.assertEqual(stopped, dead)
                    for name in dead:
                        self.assertIn(name, log.getvalue())
                    self.assertNotIn(live, log.getvalue())

    def test_term_during_unit_submission(self):
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp, "agent_walk.py")
            script.write_text(r"""
import os, signal, subprocess, sys, time
from pathlib import Path
sys.path[:0] = [sys.argv[2] + "/tools", sys.argv[2] + "/tests"]
import agent_walk as aw
import rt_stand

unit = Path(__file__).with_name("active")
def run(cmd, **kwargs):
    if cmd[0] == "systemd-run":
        unit.touch()  # accepted by the manager, launch has not returned
        target = sys.argv[3]
        if target == "failure":
            return subprocess.CompletedProcess(cmd, 1, "", "failed after submission")
        os.kill(os.getppid() if target == "supervisor" else os.getpid(),
                signal.SIGINT if target == "interrupt" else signal.SIGTERM)
        time.sleep(0.2)
        unit.with_name("submitted").touch()
    elif cmd[2] == "stop":
        assert cmd[3] == units.name("a-core")
        unit.unlink(missing_ok=True)
    else:
        assert cmd[2] == "list-units"
    return subprocess.CompletedProcess(cmd, 0, "", "")

subprocess.run = run
units = rt_stand.Units(f"{os.getpid()}-42", {}, sys.argv[2])
try:
    with aw.interrupts_raise():
        try:
            units.start("a-core", ["true"], sys.argv[2])
            time.sleep(3)
        finally:
            units.stop_all()
except rt_stand.StandError:
    sys.exit(1)
except aw._Interrupted:
    try:
        units.start("b-core", ["true"], sys.argv[2])
    except rt_stand.StandError:
        sys.exit(3)
""")
            for target in ("supervisor", "direct", "interrupt", "failure"):
                with self.subTest(target=target):
                    Path(tmp, "submitted").unlink(missing_ok=True)
                    child = aw.test_slot.start_command([sys.executable, "-I", str(script), "t1", ROOT, target])
                    self.assertEqual(child.wait(6), 1 if target == "failure" else 3)
                    self.assertFalse(Path(tmp, "active").exists())
                    if target != "failure":
                        self.assertTrue(Path(tmp, "submitted").exists())

    def test_an_interrupt_leaves_no_stand_unit_active(self):
        import signal
        import subprocess
        sys.path.insert(0, HERE)
        import rt_stand
        if not rt_stand.systemd_user_ok():
            self.skipTest("no user systemd manager here")
        for sig in (signal.SIGTERM, signal.SIGINT):
            tag = f"test-{os.getpid()}-{int(sig)}"
            tmp = tempfile.mkdtemp(dir=os.environ.get("TMPDIR") or None)
            child = subprocess.Popen([sys.executable, "-I", "-c", STAND_CHILD, ROOT, tag, tmp])
            try:
                end = time.time() + 60
                while not os.path.exists(os.path.join(tmp, "up")) and time.time() < end and child.poll() is None:
                    time.sleep(0.2)
                prefix = f"{rt_stand.UNIT_PREFIX}{tag}-"
                up = rt_stand.active_units(prefix)
                self.assertEqual(len(up), 3, up)
                r = subprocess.run(["systemctl", "--user", "show", "-p", "RuntimeMaxUSec", up[0]],
                                   capture_output=True, text=True)
                self.assertIn("RuntimeMaxUSec=1h", r.stdout, "a unit outlives a SIGKILLed runner by at most its cap")
                child.send_signal(sig)
                self.assertEqual(child.wait(90), 3, sig.name)
                self.assertEqual(rt_stand.active_units(prefix), [], f"after {sig.name}")
            finally:
                if child.poll() is None:
                    child.kill()
                for u in rt_stand.active_units(f"{rt_stand.UNIT_PREFIX}{tag}-"):
                    subprocess.run(["systemctl", "--user", "stop", u], capture_output=True)
                import shutil
                shutil.rmtree(tmp, ignore_errors=True)

    def test_the_stand_phase_names_the_missing_modem(self):
        tmp = tempfile.mkdtemp(dir=os.environ.get("TMPDIR") or None)
        try:
            s = aw._tier_summary("T1", "x")
            aw.run_stand_phase(s, tmp, "/bin/true", None, out=lambda *_: None)
            p = s["phases"][-1]
            self.assertEqual((p["result"], p["steps"][0]["label"]), ("fail", "stand up"))
            self.assertIn("--modem-bin DIR or GALE_MODEM_BIN", p["steps"][0]["evidence"][0])
            self.assertIn("DIR/bin", p["steps"][0]["evidence"][0])
            self.assertEqual(s["first_failure"]["step"], "stand up")
        finally:
            import shutil
            shutil.rmtree(tmp, ignore_errors=True)

    def test_t1_takes_modem_bin(self):
        seen = {}
        real = aw.run_t1
        aw.run_t1 = lambda *a, **k: seen.update(k) or 0
        try:
            self.assertEqual(aw.main_tier("t1", ["--modem-bin", "/x/bin"]), 0)
            self.assertEqual(seen["modem_bin"], "/x/bin")
        finally:
            aw.run_t1 = real

    def test_t1_groundzero_flag_runs_its_phase_alone(self):
        seen = {}
        real = aw.run_t1
        aw.run_t1 = lambda *a, **k: seen.update(k) or 0
        try:
            self.assertEqual(aw.main_tier("t1", ["--groundzero"]), 0)
            self.assertIs(seen["groundzero"], True)
            self.assertFalse(seen["aqc"])
        finally:
            aw.run_t1 = real
        tmp = tempfile.mkdtemp(dir=os.environ.get("TMPDIR") or None)
        real_lock = aw.T1_LOCK
        aw.T1_LOCK = os.path.join(tmp, "t1-ports.lock")     # not the host's: the test fakes every stand
        self.addCleanup(setattr, aw, "T1_LOCK", real_lock)
        try:
            rc, s, stands = self._t1(tmp, groundzero=True)
            self.assertEqual(stands, ["groundzero"], "Ground Zero alone: no other stand")
            self.assertEqual(rc, 0)
            with self.assertRaises(aw.WalkError):
                aw.run_t1(groundzero=True, aqc=True, summary_dir=os.path.join(tmp, "x"), out=lambda *_: None)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def _t1(self, tmp, during=None, out=lambda *_: None, **k):
        """run_t1 with its inputs, its phases and its pair faked: (exit code, summary, run_stand_phase calls)."""
        import t1_inputs
        names = ("run_appa_tx_phase", "run_m110d_wid0_phase", "run_power_phase", "run_tuner_phase", "run_wwv_clock_phase", "run_stand_phase", "run_aqc_phase", "run_groundzero_phase", "run_payload_mode_phase", "run_station_tables_phase", "start_pair", "_stop", "pair_service",
                 "_check", "_fold_roundtrip")
        real = {n: getattr(aw, n) for n in names}
        real_resolve, stands, got = t1_inputs.resolve, [], {}
        t1_inputs.resolve = lambda *a, **kw: {"core_bin": "/c", "services_from": "/s", "modem_bin": "/m", "core_commit": None,
                                              "env": {}, "steps": []}
        aw.run_appa_tx_phase = lambda *a, **kw: None
        aw.run_m110d_wid0_phase = lambda *a, **kw: None
        aw.run_power_phase = lambda *a, **kw: None
        aw.run_tuner_phase = lambda *a, **kw: None
        aw.run_wwv_clock_phase = lambda s, *a, **kw: stands.append("wwv clock")
        aw.run_stand_phase = lambda s, *a, **kw: stands.append(kw.get("reply_windows", False)) or (during and during())
        aw.run_aqc_phase = lambda s, *a, **kw: stands.append("aqc")
        aw.run_groundzero_phase = lambda s, *a, **kw: stands.append("groundzero")
        aw.run_payload_mode_phase = lambda s, *a, **kw: stands.append("payload modes")
        aw.run_station_tables_phase = lambda s, *a, **kw: s["phases"].append(
            {"name": "T1 station tables", "result": "pass", "seconds": 0, "steps": []})
        aw.start_pair = lambda *a, **kw: (None, None)
        aw._stop = lambda *a, **kw: None
        aw.pair_service = lambda *a: "svc"
        aw._check = lambda label, *a, **kw: aw._step_rec(label, True, 0, [])
        aw._fold_roundtrip = lambda s, *a, **kw: got.setdefault("summary", s)
        try:
            with patch.dict(os.environ, PATH=tmp):  # no host systemctl in a simulated T1
                rc = aw.run_t1(summary_dir=os.path.join(tmp, "out"), out=out, build=False, **k)
            with open(os.path.join(tmp, "out", "last.json")) as f:
                return rc, json.load(f), stands
        finally:
            t1_inputs.resolve = real_resolve
            for n, f in real.items():
                setattr(aw, n, f)

    def _lock_path(self, tmp):
        real = aw.T1_LOCK
        aw.T1_LOCK = os.path.join(tmp, "state", "t1-ports.lock")
        self.addCleanup(setattr, aw, "T1_LOCK", real)

    @staticmethod
    def _lock_free():
        import fcntl
        fd = os.open(aw.T1_LOCK, os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            return False
        finally:
            os.close(fd)

    def test_t0_stub_e2e_takes_its_ports_lock_and_lets_go(self):
        """Two T0 runs on one host collided on 5173 (2026-12-10): the stub e2e holds T0_E2E_LOCK while it runs."""
        import fcntl
        import t1_inputs
        tmp = tempfile.mkdtemp(dir=os.environ.get("TMPDIR") or None)
        real = (aw.T0_E2E_LOCK, t1_inputs.resolve, aw._check)
        aw.T0_E2E_LOCK = os.path.join(tmp, "state", "t0-e2e-ports.lock")
        held = []

        def free():
            fd = os.open(aw.T0_E2E_LOCK, os.O_RDWR)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return True
            except BlockingIOError:
                return False
            finally:
                os.close(fd)
        try:
            t1_inputs.resolve = lambda *a, **kw: {"env": {}}
            aw._check = lambda *a, **kw: held.append(free()) or {"label": aw.T0_E2E, "result": "pass"}
            aw.run_t0_e2e(tmp, out=lambda *_: None)
            self.assertEqual(held, [False], "the lock is held while the stub e2e runs")
            self.assertTrue(free(), "and let go after")
            self.assertNotEqual(aw.T0_E2E_LOCK, aw.T1_LOCK, "T1 serves on other ports: its own lock")
        finally:
            aw.T0_E2E_LOCK, t1_inputs.resolve, aw._check = real
            shutil.rmtree(tmp, ignore_errors=True)

    def test_t1_holds_the_ports_lock_through_the_stand_and_lets_go(self):
        tmp = tempfile.mkdtemp(dir=os.environ.get("TMPDIR") or None)
        try:
            self._lock_path(tmp)
            held = []
            rc, s, stands = self._t1(tmp, during=lambda: held.append(self._lock_free()))
            self.assertEqual(held, [False, False], "the lock is held while each stand runs")
            self.assertTrue(self._lock_free(), "and released when the run ends")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_t1_lets_go_of_the_ports_lock_after_a_failing_stand(self):
        tmp = tempfile.mkdtemp(dir=os.environ.get("TMPDIR") or None)
        try:
            self._lock_path(tmp)

            def boom():
                raise aw.DriverError("stand blew up")
            with self.assertRaises(aw.DriverError):
                self._t1(tmp, during=boom)
            self.assertTrue(self._lock_free(), "a failed stand leaves no lock behind")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_a_second_holder_waits_until_the_first_lets_go_and_says_so(self):
        import threading
        tmp = tempfile.mkdtemp(dir=os.environ.get("TMPDIR") or None)
        try:
            self._lock_path(tmp)
            said, got_it = [], threading.Event()

            def second():
                with aw.t1_ports_lock(out=said.append):
                    got_it.set()
            with aw.t1_ports_lock(out=lambda *_: None):
                t = threading.Thread(target=second)
                t.start()
                self.assertFalse(got_it.wait(0.5), "the second holder waits while the first holds")
                self.assertEqual(len(said), 1)
                self.assertIn("waiting", said[0])
            self.assertTrue(got_it.wait(5), "and takes the lock once the first lets go")
            t.join(5)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_default_t1_runs_the_reply_windows_stand_after_the_controller_stand(self):
        tmp = tempfile.mkdtemp(dir=os.environ.get("TMPDIR") or None)
        try:
            rc, s, stands = self._t1(tmp)
            self.assertIn("T1 station tables", [p["name"] for p in s["phases"]])
            self.assertEqual(stands, [False, True, "aqc", "groundzero", "payload modes", "wwv clock"],
                             "the controller stand, then the reply-windows stand, then the AQC stand, then Ground Zero, then the payload modes, then the WWV clock")
            self.assertEqual(rc, 0)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_skip_station_tables_keeps_other_t1_phases(self):
        with tempfile.TemporaryDirectory() as tmp:
            rc, summary, stands = self._t1(tmp, skip_station_tables=True)
            self.assertEqual(rc, 0)
            self.assertIn("110D channel measurement", [p["name"] for p in summary["phases"]])
            self.assertNotIn("T1 station tables", [p["name"] for p in summary["phases"]])
            self.assertEqual(stands, [False, True, "aqc", "groundzero", "payload modes", "wwv clock"])
            with self.assertRaises(aw.WalkError):
                self._t1(tmp, station_tables=True, skip_station_tables=True)

    def test_use_running_never_passes_without_the_reply_windows(self):
        tmp = tempfile.mkdtemp(dir=os.environ.get("TMPDIR") or None)
        try:
            rc, s, stands = self._t1(tmp, use_running=True)
            self.assertEqual(stands, [], "no stand against cores started elsewhere")
            self.assertEqual(rc, 1)
            pm = s["phases"][-1]
            self.assertEqual((pm["name"], pm["result"]), ("T1 payload modes", "skip"), "the payload modes need their stand")
            p = next(x for x in s["phases"] if x["name"] == aw.T1_RW_STAND)
            self.assertEqual((p["name"], p["result"]), (aw.T1_RW_STAND, "fail"))
            self.assertIn("--use-running", p["steps"][0]["label"])
            self.assertEqual(s["first_failure"]["phase"], aw.T1_RW_STAND)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_reply_windows_is_not_a_flag_and_payload_modes_still_is(self):
        with self.assertRaisesRegex(aw.WalkError, "unknown option --reply-windows"):
            aw.main_tier("t1", ["--reply-windows"])
        seen = {}
        real = aw.run_t1
        aw.run_t1 = lambda *a, **k: seen.update(k) or 0
        try:
            self.assertEqual(aw.main_tier("t1", ["--payload-modes"]), 0)
            self.assertEqual(seen["payload_modes"], True)
            self.assertNotIn("reply_windows", seen)
        finally:
            aw.run_t1 = real
        with self.assertRaisesRegex(aw.WalkError, "its own controller stand"):
            aw.run_t1(use_running=True, payload_modes=True)

    def _rw_stand(self, tmp, arq_fails=(), pending=None, grants=(), standing_only=False):
        """run_stand_phase(reply_windows=True) on a made-up stand, after an earlier phase failed: the ARQ directions
        and subsequent steps in call order."""
        if HERE not in sys.path:
            sys.path.insert(0, HERE)
        pending = [] if pending is None else pending
        import rt_stand

        class Units:
            prefix = "gale-rt-test-"

            def active(self):
                return []

        class Station:
            k = "a"

            def p(self, path):
                return os.path.join(tmp, path)

            def api(self, cmd, **req):
                if cmd == "queue":
                    return {"ok": True, "messages": list(pending)}
                if cmd == "cancel":
                    pending.remove(next(m for m in pending if m["id"] == req["id"]))
                    return {"ok": True}
                if cmd == "status":
                    return {"ok": True, "queued": 0, "written": len(pending),
                            "keying": {"standing": [], "grants": list(grants)}}
                raise AssertionError(cmd)

        station = Station()
        key_log = station.p(f"gk/state/{rt_stand.gale_key.LOG_NAME}")
        os.makedirs(os.path.dirname(key_log), exist_ok=True)
        with open(key_log, "w", encoding="utf-8") as file:
            for mode in ("routing", "auto_qsl", "ale"):
                file.write(json.dumps({"event": "key-up", "service": rt_stand.SERVICE, "standing": mode}) + "\n")

        active = []
        patterns = []

        class Stand:
            def __init__(self, *a, **k):
                self.kw, self.root, self.logdir, self.units, self.st = k, tmp, os.path.join(tmp, "logs"), Units(), [station]
                os.makedirs(self.logdir, exist_ok=True)

            def up(self):
                active.append(self)

            def close(self):
                active.remove(self)

            def remove(self):
                pass

        names = ("address_step", "_check", "_fold_roundtrip", "run_arq_case", "run_ale_case",
                 "run_standing_step_case", "run_emcon_step_case")
        real = {n: getattr(aw, n) for n in names}
        real_stand, calls = rt_stand.Stand, []
        rt_stand.Stand = Stand
        aw.address_step = lambda ask, svc, want, var: ({"label": var, "result": "pass", "seconds": 0, "evidence": []},
                                                       None, want)

        def check(label, argv, *args, env, **kw):
            stand, = active
            pattern = argv[argv.index("--grep") + 1]
            patterns.append(pattern)
            self.assertEqual(stand.kw["relay"], "T1: standing routing" in pattern)
            self.assertEqual(stand.kw["relay"], "GALE_C_ADDR" in env)
            return {"label": label, "result": "pass", "seconds": 0, "evidence": []}

        aw._check = check
        aw._fold_roundtrip = lambda s, d, n, pw, prefix='': s["phases"].append({"name": prefix + "playwright",
                                                                                "result": "pass", "seconds": 0,
                                                                                "steps": [pw]})

        def pair_only(s, root, stand, env, *args):
            self.assertEqual(active, [stand])
            self.assertFalse(stand.kw["relay"])
            self.assertFalse({"GALE_C_ADDR", "GALE_C_URL", "GALE_C_API"} & env.keys())

        def arq(s, *a, reply_windows=False, reverse=False, **kw):
            pair_only(s, *a)
            self.assertFalse(pending, "ARQ started with traffic left in the queue")
            calls.append((reply_windows, reverse))
            s["phases"].append({"name": "arq", "result": "fail" if reverse in arq_fails else "pass", "seconds": 0,
                                "steps": []})
        aw.run_arq_case = arq
        aw.run_standing_step_case = lambda *a: pair_only(*a) or calls.append("standing")
        aw.run_emcon_step_case = lambda *a: pair_only(*a) or calls.append("emcon")
        aw.run_ale_case = lambda *a, **kw: calls.append("ale")
        s = aw._tier_summary("T1", "x")
        s["phases"].append({"name": "playwright", "result": "fail", "seconds": 0, "steps": []})
        s["first_failure"] = {"phase": "playwright", "walk": None, "step": "#105", "reason": "x", "last_event": None}
        try:
            with patch.object(rt_stand, "api_call", return_value={"ok": True}) as api:
                aw.run_stand_phase(s, tmp, "/bin/true", "/m", out=lambda *_: None, reply_windows=True,
                                   standing_only=standing_only)
            self.assertFalse(active)
            self.assertEqual(patterns[0], "T1: standing routing")
            if calls:
                self.assertEqual(len(patterns), 2)
                self.assertIn("T1: a kiosk standing grant", patterns[1])
                self.assertEqual(aw.STAND_TEST in patterns[1], not standing_only)
                if standing_only:
                    self.assertEqual([c.args[1]["cmd"] for c in api.call_args_list], ["book_put", "book_put"])
            else:
                self.assertEqual(len(patterns), 1)
        finally:
            rt_stand.Stand = real_stand
            for n, f in real.items():
                setattr(aw, n, f)
        return calls, s

    def test_standing_only_uses_a_fresh_pair_after_relay(self):
        with tempfile.TemporaryDirectory() as tmp:
            calls, _ = self._rw_stand(tmp, standing_only=True)
            self.assertEqual(calls, ["standing", "emcon"])

    def test_relay_clears_only_its_own_written_rows_before_arq(self):
        if HERE not in sys.path:
            sys.path.insert(0, HERE)
        import rt_stand
        rows = [dict(id=str(i), service=rt_stand.SERVICE, to=rt_stand.address(rt_stand.RELAY_DEST),
                     direction="out", state="written") for i in range(2)]
        with tempfile.TemporaryDirectory() as tmp:
            calls, _ = self._rw_stand(tmp, pending=rows)
            self.assertEqual(rows, [])
            self.assertEqual(calls, [(True, False), (True, True), "standing", "emcon"])
            other = dict(id="other", service=rt_stand.SERVICE, to=rt_stand.address(rt_stand.STATIONS[1]),
                         direction="out", state="written")
            rows.append(other)
            calls, summary = self._rw_stand(tmp, pending=rows)
            self.assertEqual(summary["phases"][1]["result"], "fail")
            self.assertEqual(rows, [other])
            self.assertEqual(calls, [])
            calls, summary = self._rw_stand(tmp, grants=["routing"])
            self.assertEqual(summary["phases"][1]["result"], "fail")
            self.assertEqual(calls, [])

    def test_the_reply_windows_run_both_ways_after_an_earlier_phase_failed(self):
        tmp = tempfile.mkdtemp(dir=os.environ.get("TMPDIR") or None)
        try:
            calls, s = self._rw_stand(tmp)
            self.assertEqual(calls, [(True, False), (True, True), "standing", "emcon"], "gated on its own stand, not on #105's failure")
            self.assertTrue(s["phases"][3]["name"].startswith(aw.T1_RW_STAND))
            self.assertEqual(s["first_failure"]["step"], "#105", "the earlier failure stays the first")
            calls, _ = self._rw_stand(tmp, arq_fails=(False,))
            self.assertEqual(calls, [(True, False)], "a failed forward case stops the reverse")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_a_relative_summary_dir_is_made_absolute(self):
        # #93: Playwright runs from apps/gale-web, so a relative --summary-dir never reaches it.
        seen = {}
        names = ("run_t0", "run_t1", "run_t2", "run_t3")
        real = {n: getattr(aw, n) for n in names}

        def fake(name):
            def run(*a, **k):
                seen[name] = k.get("summary_dir", a[{"run_t0": 0, "run_t1": 4, "run_t2": 1, "run_t3": 1}[name]])
                return 0
            return run
        for n in names:
            setattr(aw, n, fake(n))
        try:
            for tier in ("t0", "t1", "t2", "t3"):
                self.assertEqual(aw.main_tier(tier, ["--summary-dir", os.path.join("rel", "out")]), 0)
                got = seen["run_" + tier]
                self.assertTrue(os.path.isabs(got), f"{tier}: {got}")
                self.assertEqual(got, os.path.abspath(os.path.join("rel", "out")), tier)
            self.assertEqual(aw.main_tier("t0", ["--summary-dir", "/abs/out"]), 0)
            self.assertEqual(seen["run_t0"], "/abs/out")
        finally:
            for n, f in real.items():
                setattr(aw, n, f)


GIVEN_ENV = ("GALE_CORE_BIN", "GALE_CORE_SERVICES", "GALE_MODEM_BIN", "GALE_CHROME", "PLAYWRIGHT_BROWSERS_PATH")


def _exe(path):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write("#!/bin/sh\n")
    os.chmod(path, 0o755)
    return path


class FakeOps:
    """t1_inputs.Ops with every fetch, build and install faked: each records its call and makes what
    the real one would, or fails as told."""

    def __init__(self, root, sha="a" * 40, key="k1", npm_fails=False, fetch_fails=False, core_fails=None,
                 modem_fails=False, browser_fails=False, gone=()):
        self.root, self.sha, self.key, self.gone = root, sha, key, set(gone)
        self.npm_fails, self.fetch_fails, self.core_fails = npm_fails, fetch_fails, core_fails
        self.modem_fails, self.browser_fails = modem_fails, browser_fails
        self.calls = []
        self.web = os.path.join(root, "web")

    def which(self, tool):
        return None if tool in self.gone else "/usr/bin/" + tool

    def npm_ci(self, logdir):
        self.calls.append("npm_ci")
        if self.npm_fails:
            return "npm ci exit 1 (log: x)"
        os.makedirs(os.path.join(self.web, "node_modules"), exist_ok=True)
        return None

    def browser_dirs(self, pw, logdir):
        self.calls.append("browser_dirs")
        return [os.path.join(pw, "chromium_headless_shell-1"), os.path.join(pw, "ffmpeg-1")], None

    def browser_install(self, pw, logdir):
        self.calls.append("browser_install")
        if self.browser_fails:
            return "playwright install exit 1"
        ti = __import__("t1_inputs")
        for d in self.browser_dirs(pw, logdir)[0]:
            os.makedirs(d, exist_ok=True)
            open(os.path.join(d, "INSTALLATION_COMPLETE"), "w").close()
            if "headless_shell" in d:  # as Playwright lays out BROWSER: its program one folder down
                _exe(os.path.join(d, "chrome-headless-shell-linux64", ti.BROWSER_EXE))
        return None

    def core_commit(self, ref, logdir):
        self.calls.append("core_commit")
        return (None, f"fetch of {ref} failed (exit 128: no route)") if self.fetch_fails else (self.sha, None)

    def core_checkout(self, sha, src, logdir):
        self.calls.append("core_checkout")
        fx = os.path.join(src, "src", "appliance-core", "tests", "fixtures", "services")
        os.makedirs(fx, exist_ok=True)
        with open(os.path.join(fx, "alpha.json"), "w") as f:
            f.write(sha)
        return None

    def core_build(self, src, build, logdir):
        self.calls.append("core_build")
        if self.core_fails:
            return None, self.core_fails
        return _exe(os.path.join(build, "appliance-core")), None

    def modem_key(self):
        return self.key

    def build_modem(self, out_dir):
        self.calls.append("build_modem")
        if self.modem_fails:
            return None, "cmake finds no C++ compiler: apt install g++ (log: x)"
        for n in __import__("t1_inputs").BUILT_MODEM_PROGRAMS:
            _exe(os.path.join(out_dir, "bin", n))
        return os.path.join(out_dir, "bin"), None


class T1Inputs(unittest.TestCase):
    """tools/t1_inputs.py: T1 takes each input given, else kept, else made; all missing ones at once."""

    def setUp(self):
        sys.path.insert(0, os.path.join(ROOT, "tools"))
        import t1_inputs
        self.ti = t1_inputs
        self.tmp = tempfile.mkdtemp(dir=os.environ.get("TMPDIR") or None)
        self.cache = os.path.join(self.tmp, "cache")
        self.env = {"PLAYWRIGHT_BROWSERS_PATH": os.path.join(self.tmp, "pw")}

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def resolve(self, ops, **k):
        return self.ti.resolve(env=k.pop("env", self.env), logdir=os.path.join(self.tmp, "logs"), ops=ops,
                               cache=self.cache, web=ops.web, out=lambda *_: None, **k)

    def test_nothing_given_makes_all_then_keeps_them(self):
        ops = FakeOps(self.tmp)
        got = self.resolve(ops)
        self.assertEqual(ops.calls, ["npm_ci", "browser_dirs", "browser_install", "browser_dirs", "core_commit",
                                     "core_checkout", "core_build", "build_modem"])
        d = os.path.join(self.cache, "core", "a" * 40)
        self.assertEqual(got["core_bin"], os.path.join(d, "appliance-core"))
        self.assertEqual(os.listdir(got["services_from"]), ["alpha.json"])
        self.assertEqual(got["modem_bin"], os.path.join(self.cache, "modem", "k1", "bin"))
        self.assertEqual(got["core_commit"], "a" * 40)
        exe = os.path.join(self.env["PLAYWRIGHT_BROWSERS_PATH"], "chromium_headless_shell-1", "chrome-headless-shell-linux64",
                           self.ti.BROWSER_EXE)
        self.assertEqual(got["env"], {"PLAYWRIGHT_BROWSERS_PATH": self.env["PLAYWRIGHT_BROWSERS_PATH"],
                                      self.ti.T1_BROWSER_ENV: exe})
        self.assertTrue(all(x["how"].startswith("made") for x in got["steps"]), got["steps"])
        ops.calls.clear()
        again = self.resolve(ops)
        self.assertEqual(ops.calls, ["browser_dirs", "core_commit"], "kept: nothing built, installed or checked out")
        self.assertEqual({k: again[k] for k in ("core_bin", "services_from", "modem_bin")},
                         {k: got[k] for k in ("core_bin", "services_from", "modem_bin")})
        self.assertTrue(all(x["how"].startswith(("kept", "there")) for x in again["steps"]), again["steps"])

    def test_rlsu_sources_change_the_modem_key(self):
        subprocess.run(["git", "init", "-q", self.tmp], check=True)
        src = os.path.join(self.tmp, "src")
        os.makedirs(src)
        with patch.object(self.ti, "REPO", self.tmp):
            ops = self.ti.Ops()
            for filename in sorted(os.listdir(os.path.join(ROOT, "src"))):
                if not filename.startswith("ale3g"):
                    continue
                with self.subTest(filename=filename):
                    path = os.path.join(src, filename)
                    before = ops.modem_key()
                    with open(path, "w") as f:
                        f.write("first version")
                    first = ops.modem_key()
                    with open(path, "w") as f:
                        f.write("second version")
                    self.assertNotEqual(before, first)
                    self.assertNotEqual(first, ops.modem_key())

    def test_rlsu_programs_are_in_the_made_modem_set(self):
        got = self.resolve(FakeOps(self.tmp))
        for name in ("ale3g-gen", "ale3g-decode"):
            self.assertTrue(os.access(os.path.join(got["modem_bin"], name), os.X_OK), name)

    def test_a_new_key_builds_again_and_drops_the_stale_one(self):
        self.resolve(FakeOps(self.tmp))
        ops = FakeOps(self.tmp, sha="b" * 40, key="k2")
        got = self.resolve(ops)
        self.assertIn("core_build", ops.calls)
        self.assertIn("build_modem", ops.calls)
        self.assertEqual(os.listdir(os.path.join(self.cache, "core")), ["b" * 40])
        self.assertEqual(os.listdir(os.path.join(self.cache, "modem")), ["k2"])
        with open(os.path.join(got["services_from"], "alpha.json")) as f:
            self.assertEqual(f.read(), "b" * 40, "the services of the new commit")

    def test_given_inputs_are_used_and_nothing_is_made(self):
        ops = FakeOps(self.tmp)
        os.makedirs(os.path.join(ops.web, "node_modules"))
        core = _exe(os.path.join(self.tmp, "given", "core"))
        svc = os.path.join(self.tmp, "given", "svc")
        os.makedirs(svc)
        modem = os.path.join(self.tmp, "given", "modem")
        for n in __import__("t1_inputs").MODEM_PROGRAMS:
            _exe(os.path.join(modem, "bin", n))
        chrome = _exe(os.path.join(self.tmp, "given", "chrome"))
        got = self.resolve(ops, core_bin=core, services_from=svc, modem_bin=modem, env={"GALE_CHROME": chrome})
        self.assertEqual(ops.calls, [], "given: no fetch, build or install")
        self.assertEqual((got["core_bin"], got["services_from"], got["modem_bin"]), (core, svc, os.path.join(modem, "bin")),
                         "--modem-bin DIR takes DIR/bin, as rt_stand.py build DIR makes it")
        self.assertEqual(got["env"], {self.ti.T1_BROWSER_ENV: chrome})
        got = self.resolve(ops, env=dict(self.env, GALE_CORE_BIN=core, GALE_CORE_SERVICES=svc,
                                         GALE_MODEM_BIN=os.path.join(modem, "bin"), GALE_CHROME=chrome))
        self.assertEqual((got["core_bin"], got["modem_bin"]), (core, os.path.join(modem, "bin")), "the env, and DIR/bin itself")

    def test_a_bad_given_input_is_missing_not_replaced(self):
        ops = FakeOps(self.tmp)
        with self.assertRaises(self.ti.InputsMissing) as cm:
            self.resolve(ops, core_bin="/nonexistent/core", modem_bin=self.tmp)
        names = [n for n, _ in cm.exception.missing]
        self.assertEqual(names, [self.ti.N_CORE, self.ti.N_MODEM])
        self.assertNotIn("core_build", ops.calls)
        self.assertNotIn("build_modem", ops.calls)

    def test_one_missing_names_it_and_its_package(self):
        ops = FakeOps(self.tmp, core_fails=self.ti.cmake_why("-- x\nCMake Error at CMakeLists.txt:17:\n  Could NOT find "
                                                              "SQLite3 (missing: SQLite3_INCLUDE_DIR)\n", "core-build.log"))
        with self.assertRaises(self.ti.InputsMissing) as cm:
            self.resolve(ops)
        self.assertEqual([n for n, _ in cm.exception.missing], [self.ti.N_CORE])
        text = str(cm.exception)
        self.assertTrue(text.startswith("1 input could not be found or made"), text)
        self.assertIn("cmake finds no SQLite3: apt install libsqlite3-dev", text)
        self.assertIn("build_modem", ops.calls, "the other inputs are still made, so one run names everything")

    def test_several_missing_in_one_message(self):
        ops = FakeOps(self.tmp, npm_fails=True, fetch_fails=True, gone=("cmake",))
        with self.assertRaises(self.ti.InputsMissing) as cm:
            self.resolve(ops)
        m = dict(cm.exception.missing)
        self.assertEqual(list(m), [self.ti.N_DEPS, self.ti.N_BROWSER, self.ti.N_CORE, self.ti.N_SERVICES, self.ti.N_MODEM])
        self.assertIn("npm ci exit 1", m[self.ti.N_DEPS])
        self.assertIn("gale-web dependencies", m[self.ti.N_BROWSER])
        self.assertIn("fetch of marscom-release failed", m[self.ti.N_CORE])
        self.assertIn("fetch of marscom-release failed", m[self.ti.N_SERVICES])
        self.assertEqual(m[self.ti.N_MODEM], "cmake not on PATH: apt install cmake")
        self.assertEqual(str(cm.exception).count("\n  - "), 5)

    def test_a_failed_browser_install_is_missing(self):
        ops = FakeOps(self.tmp, browser_fails=True)
        with self.assertRaises(self.ti.InputsMissing) as cm:
            self.resolve(ops)
        self.assertEqual(cm.exception.missing, [(self.ti.N_BROWSER, "playwright install exit 1")])

    def test_the_browser_t1_installs_is_the_one_the_stand_s_pages_launch(self):
        """T1, 2026-12-01: t1_inputs installed chromium-headless-shell, and the stand's pages asked Playwright for the
        full chromium, which no fresh worktree has: "the stand's pages" failed. One name now: the stand launches the
        program of the browser resolve installed, and the dry run and the install both name t1_inputs.BROWSER."""
        import agent_walk as aw
        asked = []
        real = self.ti.Ops()
        real._playwright = lambda args, pw, log: (asked.append(args), (0, f"Install location: {pw}/b-1\n"))[1]
        real.browser_dirs(os.path.join(self.tmp, "pw"), self.tmp)
        real.browser_install(os.path.join(self.tmp, "pw"), self.tmp)
        self.assertEqual(asked, [["install", "--dry-run", self.ti.BROWSER], ["install", self.ti.BROWSER]])
        ops = FakeOps(self.tmp)
        got = self.resolve(ops)
        exe = got["env"][self.ti.T1_BROWSER_ENV]
        self.assertTrue(exe.startswith(os.path.join(self.env["PLAYWRIGHT_BROWSERS_PATH"], "chromium_headless_shell-1") + "/"))
        self.assertEqual(os.path.basename(exe), self.ti.BROWSER_EXE)
        stand_env = dict(os.environ, **got["env"])
        stand_env.pop("GALE_CHROME", None)
        self.assertEqual(aw.stand_chrome(stand_env), exe)
        # kept on the next run, the same program
        self.assertEqual(self.resolve(ops)["env"][self.ti.T1_BROWSER_ENV], exe)

    def test_an_install_without_the_browser_s_program_is_missing(self):
        ops = FakeOps(self.tmp)
        ops.browser_dirs = lambda pw, logdir: ([os.path.join(pw, "ffmpeg-1")], None)
        with self.assertRaises(self.ti.InputsMissing) as cm:
            self.resolve(ops)
        self.assertEqual([n for n, _ in cm.exception.missing], [self.ti.N_BROWSER])
        self.assertIn(f"{self.ti.BROWSER_EXE} is not in", str(cm.exception))

    def test_the_core_ref_is_ci_s(self):
        sys.path.insert(0, HERE)
        import ci
        self.assertEqual(self.ti.default_core_ref(), ci.DEFAULT_CORE_REF)

    def test_modem_dir_takes_dir_or_dir_bin(self):
        for n in __import__("t1_inputs").MODEM_PROGRAMS:
            _exe(os.path.join(self.tmp, "m", "bin", n))
        self.assertEqual(self.ti.modem_dir(os.path.join(self.tmp, "m")), os.path.join(self.tmp, "m", "bin"))
        self.assertEqual(self.ti.modem_dir(os.path.join(self.tmp, "m", "bin")), os.path.join(self.tmp, "m", "bin"))
        self.assertIsNone(self.ti.modem_dir(self.tmp))


class Air(unittest.TestCase):
    """tests/rt_air.py: each spooled burst once, at 48 kHz mono, in order, then quiet noise."""

    def test_a_burst_then_the_quiet(self):
        import array
        import wave
        sys.path.insert(0, HERE)
        import rt_air
        tmp = tempfile.mkdtemp(dir=os.environ.get("TMPDIR") or None)
        try:
            with wave.open(os.path.join(tmp, "1.wav"), "wb") as w:   # 8 kHz stereo: resampled, first channel
                w.setnchannels(2)
                w.setsampwidth(2)
                w.setframerate(8000)
                w.writeframes(array.array("h", [1000, -7] * 800).tobytes())   # 0.1 s
            cap = rt_air.AirCapture(tmp)
            cap.t0 -= 10                         # no pacing sleeps in the test
            got = array.array("h")
            for _ in range(15):
                n, data = cap.read(480)
                self.assertEqual((n, len(data)), (480, 960))
                got.frombytes(data)
            self.assertEqual(list(got[:4800]), [1000] * 4800, "0.1 s of the burst at 48 kHz, its first channel")
            self.assertTrue(all(abs(v) <= rt_air.NOISE for v in got[4800:]), "then the quiet")
            self.assertEqual(os.listdir(tmp), [], "the burst is taken from the spool once")
        finally:
            import shutil
            shutil.rmtree(tmp, ignore_errors=True)

    def test_the_air_is_channel_aware(self):
        """A burst names the dial its sender keyed on; the far station hears it only on that dial (rt_air --dial-file)."""
        import array
        import wave
        sys.path.insert(0, HERE)
        import rt_air
        tmp = tempfile.mkdtemp(dir=os.environ.get("TMPDIR") or None)
        dial = os.path.join(tmp, "far-dial")
        try:
            self.assertEqual((rt_air.burst_dial("17-7102000.wav"), rt_air.burst_dial("17.wav")), (7102000, None))
            spool = os.path.join(tmp, "air")
            os.makedirs(spool)
            for name in ("1-7102000.wav", "2-14109000.wav"):
                with wave.open(os.path.join(spool, name), "wb") as w:
                    w.setnchannels(1)
                    w.setsampwidth(2)
                    w.setframerate(48000)
                    w.writeframes(array.array("h", [1000] * 4800).tobytes())
            with open(dial, "w") as f:
                f.write("14109000\n")
            rt_air.DIAL_FILE = dial
            cap = rt_air.AirCapture(spool)
            cap.t0 -= 10
            got = array.array("h")
            for _ in range(10):
                got.frombytes(cap.read(480)[1])
            self.assertEqual(list(got[:4800]), [1000] * 4800, "the burst on the far radio's dial is heard")
            self.assertEqual(os.listdir(spool), [], "the one on another dial is dropped, never played")
            os.unlink(dial)
            self.assertIsNone(rt_air.far_dial(dial), "a far dial not known: every burst is heard, as before")
        finally:
            rt_air.DIAL_FILE = None
            import shutil
            shutil.rmtree(tmp, ignore_errors=True)


class AleCase(unittest.TestCase):
    """T1's ALE case on the stand (agent_walk.run_ale_case): the frames each station keyed, read from its air
    record, and B's answer time against A's call (MIL-STD-188-141B Appendix A: within Twr + Tdrw)."""

    def write(self, recs):
        d = tempfile.mkdtemp(dir=os.environ.get("TMPDIR"))
        self.addCleanup(shutil.rmtree, d, True)
        p = os.path.join(d, "aplay.jsonl")
        with open(p, "w") as f:
            for r in recs:
                f.write(json.dumps(r) + "\n")
        return p

    def test_frames_are_the_ale_ones_after_since(self):
        p = self.write([{"start": 5.0, "args": ["-q", "/s/keyed/20261130T000000Z-ale-1-1.48k.wav"]}, {"end": 6.6},
                        {"start": 10.0, "args": ["-q", "/s/keyed/20261130T000001Z-sis-abc-K-1a2b.48k.wav"]}, {"end": 12.0},
                        {"start": 20.0, "args": ["-q", "/s/keyed/20261130T000002Z-ale-1-2.48k.wav"]}, {"end": 21.57},
                        {"start": 30.0, "args": ["-q", "/s/keyed/x-ale-1-3.48k.wav"]}])
        self.assertEqual(aw.ale_frames(p, 0), [(5.0, 6.6), (20.0, 21.57)], "a burst is not a frame; an unended one is not")
        self.assertEqual(aw.ale_frames(p, 7), [(20.0, 21.57)])
        self.assertEqual(aw.ale_frames(p + ".none", 0), [])

    def test_the_case_is_a_walk_no_act_through_the_api_or_the_controller_socket(self):
        import inspect
        src = inspect.getsource(aw.run_ale_case)
        for word in (".ctl(", "'claim'", '"claim"', "'release'", "step_prepare", "step_confirm", "ale_call_prepare",
                     "ale_call_confirm", "ale_call_release", "core_step", "standing_prepare", "standing_off", "api_call("):
            self.assertNotIn(word, src, word)
        for walk in ("ale_steps_walk", "ale_call_walk", "ale_book_read", "ale_end_walk", "StandIO("):
            self.assertIn(walk, src, walk)
        self.assertFalse(hasattr(aw, "core_step"), "the step through the API is gone")

    def test_the_reply_start_is_read_from_the_caller_s_book_line_and_passes_only_within_twr(self):
        """The reply window on the stand and on the air (docs/ale-link.md, "The reply's start"): A's BOOK call line
        (core/ale.ts callLine) shows where B's reply started, beside Twr; within Twr passes, over it fails, none fails
        naming what is missing."""
        head = "ALE call to TESTB1 (placed 15:00:01Z): linked on N1 (svc) since 15:00:09Z; "
        line = head + ("reply started 1043.5 ms after the call (Twr 1306.7 ms; reads early by at most 4.0 ms; not counted: "
                       "the receive path, the call's player start-up)")
        self.assertEqual(aw.reply_start(line), {"ms": 1043.5, "twr": 1306.7, "early": 4.0, "measured": {},
                                                "not": ["the receive path", "the call's player start-up"]})
        self.assertEqual(aw.reply_verdict(line), (True, "the reply started 1043.5 ms after the call; with the 4.0 ms it can "
                                                        "read early, by 1047.5 ms at the latest, within Twr 1306.7 ms (259.2 "
                                                        "ms to spare); not counted: the receive path, the call's player start-up"))
        b = "ms after the call (Twr 1306.7 ms; reads early by at most 4.0 ms)"
        self.assertTrue(aw.reply_verdict(head + f"reply started 1302.7 {b}")[0], "Twr itself, with the bound")
        ok, said = aw.reply_verdict(head + f"reply started 1302.8 {b}")
        self.assertEqual((ok, said), (False, "the reply started 1302.8 ms after the call; with the 4.0 ms it can read early, "
                                             "as late as 1306.8 ms, over Twr 1306.7 ms by 0.1 ms"))
        self.assertFalse(aw.reply_verdict(head + f"reply started -4.0 {b}")[0])
        # No bound on reading early (the call's end was the key's): unproven, whatever the value.
        ok, said = aw.reply_verdict(head + "reply started 900.0 ms after the call (Twr 1306.7 ms; may read early, not bounded)")
        self.assertEqual((ok, said[:10]), (False, "unproven: "))
        self.assertFalse(aw.reply_verdict(head + "reply started 900.0 ms after the call (Twr 1306.7 ms)")[0],
                         "a line from before the bound: unproven")
        import gale_sheet
        unknown = gale_sheet.words("ale.reply", {"ms": "900.0", "twr": gale_sheet.words("ale.unknown"), "late": "", "not": "",
                                                 "early": gale_sheet.words("ale.early-by", {"ms": "4.0"})})
        self.assertEqual(aw.reply_verdict(head + unknown),
                         (False, "the call line shows the reply start, 900.0 ms, and no Twr beside it"))
        none = gale_sheet.words("ale.no-reply-start")
        self.assertEqual(aw.reply_verdict(head + none),
                         (False, f"the call line shows no reply start ({none}), so the reply window (Twr) is not proven"))
        self.assertEqual(aw.reply_verdict(head.rstrip("; ")),
                         (False, "the call line shows no reply start (no reply start on the line), so the reply window (Twr) is not proven"))

    def test_the_stand_check_takes_off_the_player_start_up_and_holds_the_rest_to_its_tolerance(self):
        """T1: A's BOOK value against the stand's air records, less A's player start-up as measured (docs/ale-link.md,
        "The reply's start"): within -4 to +22 ms passes, else fails, and the words carry every number."""
        self.assertEqual((aw.STAND_EARLY_MS, aw.STAND_LATE_MS), (4.0, 22.0))
        ok, said = aw.stand_reply_check(1100.0, 1080.0, 15.0)
        self.assertEqual((ok, said), (True, "A's BOOK 1100.0 ms, the air records 1080.0 ms, A's player start-up 15.0 ms: "
                                            "+5.0 ms left, within -4 to +22 ms"))
        self.assertTrue(aw.stand_reply_check(1081.0, 1080.0, 5.0)[0])                 # -4.0: the early edge
        self.assertFalse(aw.stand_reply_check(1080.9, 1080.0, 5.0)[0])                # early by more than the decoder can
        self.assertTrue(aw.stand_reply_check(1107.0, 1080.0, 5.0)[0])                 # +22.0: the late edge
        self.assertFalse(aw.stand_reply_check(993.1, 1095.2, 0.0)[0], "the key's tail: 102 ms early")
        # The receive path A's BOOK shows measured comes off too, so a measured term too large reads early and fails.
        self.assertEqual(aw.stand_reply_check(1100.0, 1080.0, 15.0, 1.5),
                         (True, "A's BOOK 1100.0 ms, the air records 1080.0 ms, A's player start-up 15.0 ms, the receive "
                                "path as A's BOOK measured it 1.5 ms: +3.5 ms left, within -4 to +22 ms"))
        self.assertFalse(aw.stand_reply_check(1100.0, 1080.0, 15.0, 9.5)[0])

    def test_measured_late_terms_are_read_from_the_line_and_only_they_come_off(self):
        """A's BOOK line shows the late terms the controller measured (core/ale.ts replyText); the verdict takes off
        only those (docs/ale-link.md, "The reply's start"); B's answer line reads as measurement lines."""
        head = "ALE call to TESTB1 (placed 15:00:01Z): linked on N1 (svc) since 15:00:09Z; "
        line = head + ("reply started 1353.4 ms after the call (Twr 1306.7 ms; reads early by at most 4.0 ms; measured late: "
                       "the call's player start-up to its sound card's start 45.2 ms, the receive path from its capture to "
                       "ale-link 12.3 ms; not counted: the receive path before its capture, the call's player start-up past "
                       "its sound card's start)")
        r = aw.reply_start(line)
        self.assertEqual((r["ms"], r["measured"], r["not"]),
                         (1353.4, {"tx_start": 45.2, "rx_path": 12.3},
                          ["the receive path before its capture", "the call's player start-up past its sound card's start"]))
        ok, said = aw.reply_verdict(line)
        self.assertTrue(ok, said)
        self.assertIn("less the measured late terms (the call's player start-up 45.2 ms, the receive path 12.3 ms), 1295.9 ms;", said)
        self.assertFalse(aw.reply_verdict(line.replace("12.3 ms;", "1.3 ms;"))[0], "1306.9 + 4.0 is over Twr")
        self.assertFalse(aw.reply_verdict(line.replace("1353.4", "50.0"))[0], "more measured than the start")
        a = "ALE call from TESTA1: answered, linked (svc); the answer: ale-link's frame +801.5 ms, the order +2.0 ms, " \
            "the player started +255.3 ms; 1058.8 ms from the call's decoded end to the player's start; not counted: the player's start-up"
        self.assertEqual(aw.answer_timing(a), {"phases": [("ale-link's frame", 801.5), ("the order", 2.0), ("the player started", 255.3)],
                                               "sum_ms": 1058.8, "sum_to": "the player's start", "rx_ms": None,
                                               "not": "the player's start-up"})
        self.assertEqual(aw.answer_measure_lines("ALE call from TESTA1: answered, linked (svc)"),
                         ["the answer's timing: not shown on BOOK (the station controller gave none)"])

    def test_the_case_gates_on_the_reply_start_a_s_book_shows(self):
        import inspect
        src = inspect.getsource(aw.run_ale_case)
        self.assertIn("reply_verdict(line)", src)
        self.assertIn("reply_confirmed(B, b_addr, line)", src)  # B, the radio head, calls (Alex, 2026-12-01)
        self.assertIn("stand_reply_check(", src)
        self.assertLess(src.index("reply_verdict(line)"), src.index("# 4. A's kiosk, the called station's, sends to B on the link"))

    def test_the_stand_s_browser_is_gale_chrome_when_given(self):
        d = tempfile.mkdtemp(dir=os.environ.get("TMPDIR") or None)
        try:
            given, made = _exe(os.path.join(d, "chrome")), _exe(os.path.join(d, "shell"))
            self.assertEqual(aw.stand_chrome({"GALE_CHROME": given, "GALE_T1_BROWSER": made}), given)
            self.assertEqual(aw.stand_chrome({"GALE_T1_BROWSER": made}), made)
            self.assertEqual(aw.stand_chrome({"GALE_CHROME": "/x/chrome"}), "")  # not there: no page, the reason said
            self.assertEqual(aw.stand_chrome({"PATH": "", "PLAYWRIGHT_BROWSERS_PATH": "/nowhere"}), "")
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_the_stand_s_chromium_socket_fits_under_a_long_tmpdir(self):
        """T1, 2026-12-01: with TMPDIR a worktree's .t/tmp, the stand's Chromium stopped with "Socket path too long"
        (its SingletonSocket under TMPDIR). Its TMPDIR is now a short one of its own, never under /tmp, /var/tmp or
        /dev/shm, removed when the page closes."""
        long_tmp = tempfile.mkdtemp(dir=os.environ.get("TMPDIR") or None, prefix="x" * 60)
        deep = os.path.join(long_tmp, "y" * 60)
        os.makedirs(deep)
        self.addCleanup(shutil.rmtree, long_tmp, ignore_errors=True)
        # HOME may itself be inside a deep worktree. Use the user runtime
        # directory for sockets, even when the test runner overrides XDG.
        runtime = os.environ.get("XDG_RUNTIME_DIR")
        roots = [r for r in (runtime, f"/run/user/{os.getuid()}") if r]
        short = aw.short_scratch(roots)
        self.addCleanup(shutil.rmtree, short, ignore_errors=True)
        with patch.dict(os.environ, TMPDIR=deep, HOME=deep, XDG_RUNTIME_DIR=short):
            self.assertGreater(len(os.path.join(deep, aw.CHROME_SOCKET)), aw.SOCKET_PATH_MAX)
            s = aw.short_scratch()
            try:
                self.assertLessEqual(len(os.path.join(s, aw.CHROME_SOCKET.replace("XXXXXX", "abcdef"))), aw.SOCKET_PATH_MAX)
                self.assertFalse(any(s == r or s.startswith(r + "/") for r in aw.SCRATCH_REFUSED), s)
            finally:
                shutil.rmtree(s, ignore_errors=True)
            # a root too long, or a refused one, is passed over for the next
            s = aw.short_scratch([deep, "/tmp", "/dev/shm", short])
            self.assertEqual(os.path.dirname(s), os.path.realpath(short))
            with self.assertRaises(RuntimeError):
                aw.short_scratch([deep, "/tmp"])
            # the child gets that TMPDIR, and it is gone when the page closes
            seen = os.path.join(long_tmp, "seen")
            fake = _exe(os.path.join(long_tmp, "chrome"))
            with open(fake, "w") as f:
                f.write(f'#!/bin/sh\necho "$TMPDIR" > {seen}\n')
            with open(os.path.join(long_tmp, "log"), "ab") as log:
                b = aw.BrowserCDP(fake, "http://127.0.0.1:1/", os.path.join(long_tmp, "profile"), log)
                b.proc.wait(timeout=10)
                with open(seen) as f:
                    got = f.read().strip()
                self.assertEqual(got, b.scratch)
                self.assertLessEqual(len(os.path.join(got, aw.CHROME_SOCKET)), aw.SOCKET_PATH_MAX)
                b.close()
            self.assertFalse(os.path.exists(got))

    def test_the_case_reads_settings_ale_line_on_both_pages_before_and_after_b_s_grant(self):
        """Choice 6, 2026-12-01: Gangleri's kiosk drew no ALE answers line, and no walk had read SETTINGS' line end to
        end. The stand's case now reads it as the ALE leg does (ale_answers_walk): off on A and B before any grant,
        then ON at B and still off at A after B's STEPS grant."""
        import inspect
        src = inspect.getsource(aw.run_ale_case)
        first = src.index("settings_read(\"SETTINGS reads ALE answers off on B and on A")
        after = src.index("settings_read(\"SETTINGS reads ALE answers ON at A after its grant")
        self.assertIn("{'B': 'off', 'A': 'off'}", src[first:first + 200])
        self.assertIn("{'B': 'off', 'A': 'ON'}", src[after:after + 200])
        self.assertLess(first, src.index("# 1. A's ALE answers off"))
        self.assertLess(src.index("ale_steps_walk(A, d)"), after)
        self.assertLess(after, src.index("# 3. The call linked"))
        self.assertIn("ale_answers_walk(p, d)", src)
        self.assertIn("ale-screen-", src, "a stand walk's failed screen goes to the run dir")

    def test_a_walk_that_fails_keeps_the_screen_it_failed_on_not_home(self):
        class Drv:
            def __init__(self):
                self.screen = "MAIN\nOperate\n"

            def do(self, req):
                if req["op"] == "keys":
                    self.screen = "SETTINGS\n" if req["keys"] == ["x"] else self.screen
                    return {}
                return {"text": self.screen}
        d = Drv()
        orig = aw.go_home
        aw.go_home = lambda drv: (setattr(drv, "screen", "MAIN\nOperate\n"), [])[1]
        try:
            def steps(press):
                press("x")
                raise aw.DriverError("no line")
            with self.assertRaises(aw.DriverError) as cm:
                aw._walk(d, steps)
        finally:
            aw.go_home = orig
        self.assertEqual(cm.exception.screen, "SETTINGS\n")
        self.assertEqual(d.screen, "MAIN\nOperate\n", "still left home")

    def test_turnaround_is_from_the_last_call_before_the_answer(self):
        a = [(1.0, 2.57), (6.0, 7.57), (9.5, 11.07)]
        b = [(8.6, 10.17)]
        self.assertEqual(aw.ale_turnaround(a, b), (7.57, 8.6, 8.6 - 7.57))
        self.assertLessEqual(aw.ale_turnaround(a, b)[2], aw.ALE_TWR_S + aw.ALE_TDRW_S)
        self.assertIsNone(aw.ale_turnaround(a, []))
        self.assertIsNone(aw.ale_turnaround([(9.0, 10.0)], b))
        self.assertAlmostEqual(aw.ALE_TWR_S + aw.ALE_TDRW_S, 2.0907, places=3)


if __name__ == "__main__":
    unittest.main()
