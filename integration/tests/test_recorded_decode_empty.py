# SPDX-License-Identifier: GPL-3.0-or-later
"""Offline tests for empty recordings and the per-store decode worker."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from station_fixture import example_tree  # noqa: E402
EXAMPLE = example_tree()


class EmptyRecordingTest(unittest.TestCase):
    def test_empty_closed_recording_is_skipped_and_the_run_exits_zero(self):
        # The worker rejects system temp directories, even through the harness's /proc alias.
        with tempfile.TemporaryDirectory(dir=os.environ.get("RECORDED_DECODE_WORK") or ROOT) as tmp:
            bench = Path(tmp)
            scratch = bench / "scratch"
            scratch.mkdir(mode=0o700)
            bin_dir = bench / "bin"
            bin_dir.mkdir()
            (bin_dir / "m110a_rx").write_bytes(b"stand-in")
            store = bench / "store" / "radio"
            day = store / "rec" / "2000-01-01"
            day.mkdir(parents=True)
            recording = day / "20000101T000000Z_park.flac"
            recording.write_bytes(b"")
            recording.with_suffix(".json").write_text(json.dumps({
                "closed": True, "decode_pending": hashlib.sha256(b"").hexdigest(),
            }))
            result = subprocess.run(
                [sys.executable, "-I", ROOT / "tools" / "recorded_decode.py", "--recordings", store,
                 "--scratch", scratch, "--bin-dir", bin_dir],
                capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn("deferred", result.stderr)
            listings = list((store / "captures").glob("*.modems.json"))
            self.assertEqual([row.name for row in listings], [recording.stem + ".modems.json"])
            listing = json.loads(listings[0].read_text())
            self.assertEqual(listing["recording_sha256"], hashlib.sha256(b"").hexdigest())
            self.assertEqual(listing["profile"], "wide-110a-wid10-v2")
            self.assertEqual(listing["verdicts"], [])
            self.assertIn("no audio", listing["note"])
            self.assertEqual(recording.read_bytes(), b"")
            again = subprocess.run(
                [sys.executable, "-I", ROOT / "tools" / "recorded_decode.py", "--recordings", store,
                 "--scratch", scratch, "--bin-dir", bin_dir],
                capture_output=True, text=True, timeout=60)
            self.assertEqual(again.returncode, 0, again.stderr)
            self.assertEqual(again.stderr, "")
            self.assertEqual(list(scratch.iterdir()), [])


class StoreWorkerTest(unittest.TestCase):
    def test_affinity_for_first_two_stores(self):
        sys.path.insert(0, str(ROOT / "tools"))
        import recorded_decode

        with tempfile.TemporaryDirectory(dir=ROOT) as tmp:
            bench = Path(tmp)
            store = bench / "radio"
            store.mkdir()
            scratch = bench / "scratch"
            scratch.mkdir(mode=0o700)
            (bench / "m110a_rx").touch()
            for index, expected in [(0, {1, 3, 5, 7, 9, 11}), (1, {13, 15, 1, 3, 5, 7})]:
                with self.subTest(index=index), patch.object(sys, "argv", [
                    "recorded_decode.py", "--recordings", str(store), "--scratch", str(scratch),
                    "--bin-dir", str(bench), "--store-index", str(index),
                ]), patch.object(recorded_decode.signal, "signal"), patch.object(os, "nice"), \
                        patch.object(os, "sched_getaffinity", return_value={9, 5, 7, 1, 3, 11, 13, 15}), \
                        patch.object(os, "sched_setaffinity") as set_affinity:
                    self.assertEqual(recorded_decode.main(), 0)
                    set_affinity.assert_called_once_with(0, expected)

    def test_munin_verdict_checks_each_store_and_reports_backlog(self):
        sys.path.insert(0, str(ROOT / "tools"))
        from agent_walk import munin_verdict

        status = ("store store-one active yes timeout\n"
                  "store store-two active yes signal\n"
                  "unmounted 0\nscratch ok\n")
        verdict, evidence = munin_verdict(status)
        self.assertEqual(verdict, "pass")
        self.assertIn("store-one: last pass ended timeout (backlog)", evidence)
        self.assertIn("store-two: last pass ended signal (backlog)", evidence)
        verdict, evidence = munin_verdict(status.replace("store-two active yes signal",
                                                        "store-two inactive no exit-code"))
        self.assertEqual(verdict, "fail")
        self.assertIn("store-two: recorded-decode timer is not active", evidence[0])
        self.assertIn("store-two: last run of the worker ended exit-code", evidence[0])

    def test_worker_defaults_are_relative_to_the_script(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            for name in ("scripts/deploy_recorded_decode.sh", "tools/deploy_station.py", "tools/station_files.py"):
                (repo / name).parent.mkdir(exist_ok=True)
                shutil.copy(ROOT / name, repo / name)
            ssh = repo / "ssh"
            ssh.write_text('#!/bin/sh\n[ "$5" = worker.example.invalid ]\n')
            ssh.chmod(0o700)
            command = ["bash", repo / "scripts/deploy_recorded_decode.sh", "--status"]
            env = dict(os.environ, GALE_STATION_FILES=str(repo / "empty-mirror"),
                       PATH=f"{tmp}:{os.environ['PATH']}")
            missing = subprocess.run(command, env=env, capture_output=True, text=True)
            self.assertEqual(missing.returncode, 2)
            self.assertIn("station_private/config.json", missing.stderr)
            (repo / "station_private").mkdir()
            (repo / "station_private/config.json").write_text(json.dumps({
                "worker_host": "worker.example.invalid", "bin_from": "decoder.example.invalid", "store": "fixture:radio"
            }))
            subprocess.run(command, env=env, check=True)

    def test_deploy_installs_and_enables_one_timer_per_store(self):
        with tempfile.TemporaryDirectory() as tmp:
            bench = Path(tmp)
            home = bench / "home"
            units = home / ".config" / "systemd" / "user"
            units.mkdir(parents=True)
            for suffix in ["service", "timer"]:
                (units / f"gale-recorded-decode.{suffix}").touch()
            # The fake transport executes only local fixture commands in the temporary home.
            transport = bench / "ssh"
            transport.write_text(
                '#!/bin/sh\nwhile [ "$1" = -o ]; do shift 2; done\n'
                'case "$1" in\n'
                '  fixture-decoder) exec tar -cf - --files-from /dev/null ;;\n'
                '  fixture-worker) exec sh -c "$2" ;;\n'
                '  *) exit 1 ;;\nesac\n'
            )
            systemctl = bench / "systemctl"
            systemctl.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$HOME/systemctl.log"\n')
            transport.chmod(0o700)
            systemctl.chmod(0o700)
            # #230: the deploy ships only a commit on saga main. A scratch "saga" whose main is this checkout's HEAD
            # (sharing its objects) stands in for saga, so the test deploys what it runs.
            saga = bench / "saga.git"
            git = lambda *a, **kw: subprocess.run(["git", *a], check=True, capture_output=True, text=True, **kw).stdout.strip()
            git("init", "-q", "--bare", str(saga))
            objects = git("-C", str(ROOT), "rev-parse", "--path-format=absolute", "--git-common-dir") + "/objects"
            (saga / "objects" / "info" / "alternates").write_text(objects + "\n")
            git("-C", str(saga), "update-ref", "refs/heads/main", git("-C", str(ROOT), "rev-parse", "HEAD"))
            result = subprocess.run(
                ["bash", ROOT / "scripts" / "deploy_recorded_decode.sh",
                 "--host", "fixture-worker", "--bin-from", "fixture-decoder",
                 "--store", "store-one:radio1", "--store", "store-two:radio2"],
                env=dict(os.environ, HOME=str(home), PATH=f"{bench}:{os.environ['PATH']}", GALE_SAGA_REPO=str(saga), GALE_STATION_FILES=EXAMPLE),
                capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue((units / "gale-recorded-decode@.service").is_file())
            self.assertTrue((units / "gale-recorded-decode@.timer").is_file())
            self.assertEqual((home / "systemctl.log").read_text().splitlines(), [
                "--user disable --now gale-recorded-decode.timer",
                "--user disable --now gale-recorded-decode.service",
                "--user daemon-reload",
                "--user enable --now gale-recorded-decode@store-one.timer",
                "--user enable --now gale-recorded-decode@store-two.timer",
            ])


if __name__ == "__main__":
    unittest.main()
