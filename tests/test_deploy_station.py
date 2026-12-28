#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""tools/deploy_station.py: the station map's parse, deploy and verify, on fake trees.

  python3 -I tests/test_deploy_station.py

Every tree is made here, in a temporary directory: a git checkout, a build output, "system"
paths and a manifest. Every file is owned by the user running the test, so no step needs sudo.
Nothing reaches a station.
"""
import ast
import base64
import grp
import io
import json
import os
import pwd
import re
import shutil
import socket
import stat
import shlex
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(REPO, "tools"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from station_fixture import CONFIG, example_tree, isolate_station_files  # noqa: E402
EXAMPLE = example_tree()

import deploy_station as ds  # noqa: E402
import fresh_station as fs  # noqa: E402

ME = pwd.getpwuid(os.getuid()).pw_name
MYGROUP = grp.getgrgid(os.getgid()).gr_name
STATIONS = os.path.join(EXAMPLE, "deploy", "stations")


def sh(*cmd, cwd=None):
    subprocess.run(cmd, cwd=cwd, check=True, capture_output=True)


def read(path, how="r"):
    with open(path, how) as fh:
        return fh.read()


def write(path, text, mode=0o644):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as fh:
        fh.write(text)
    os.chmod(path, mode)


# ---- the map's parse ------------------------------------------------------------------------

class Parse(unittest.TestCase):
    def test_fresh_preserves_unchanged_scanner_start_order(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as root:
            live = {"co": SimpleNamespace(path=root + "/live")}
            stage = {"co": SimpleNamespace(path=root + "/stage")}
            rel = "build/ale-scan"
            m = {"entries": [dict(kind="build", repo="co", src=rel)]}
            path = live["co"].path + "/" + rel
            write(path, "old", 0o755)
            os.utime(path, (1, 1))
            for content in ("old", "new"):
                write(stage["co"].path + "/" + rel, content, 0o755)
                ds.publish_builds(m, live, stage)
                self.assertEqual(read(path), content)
                self.assertEqual(os.stat(path).st_mtime == 1, content == "old")

    HOME = "/home/station"

    def parse(self, body):
        return ds.parse_map("station s1\nrepo r ~/r\n" + body, self.HOME, "t.map")

    def bad(self, body, words, head="station s1\nrepo r ~/r\n"):
        with self.assertRaises(ds.MapError) as cm:
            ds.parse_map(head + body, self.HOME, "t.map")
        self.assertIn(words, str(cm.exception))

    def test_every_kind(self):
        m = self.parse(
            "copy /usr/local/lib/x/a.py r:tools/a.py root:root 0755  # trailing comment\n"
            "run r:tools/b.py\n"
            "build ~/lib/bin/c r:build/c me:me 0755\n"
            "build = r:build/d\n"
            "tree /opt/web r:dist/ me:me 0664\n"
            "tree = r:web/dist\n"
            "local /etc/x.conf\n")
        self.assertEqual(m["station"], "s1")
        self.assertEqual(m["repos"], {"r": "/home/station/r"})
        e = {x["run"]: x for x in m["entries"]}
        self.assertEqual(e["/usr/local/lib/x/a.py"]["kind"], "copy")
        self.assertEqual(e["/usr/local/lib/x/a.py"]["mode"], 0o755)
        self.assertEqual((e["/usr/local/lib/x/a.py"]["owner"], e["/usr/local/lib/x/a.py"]["group"]), ("root", "root"))
        self.assertEqual(e["/home/station/r/tools/b.py"]["kind"], "run")
        self.assertEqual(e["/home/station/lib/bin/c"]["src"], "build/c")
        self.assertIsNone(e["/home/station/r/build/d"]["owner"])
        self.assertEqual(e["/opt/web"]["src"], "dist")
        self.assertEqual(e["/home/station/r/web/dist"]["kind"], "tree")
        self.assertIsNone(e["/etc/x.conf"]["repo"])

    def test_refusals(self):
        self.bad("copy /a r:x root:root 0644\n", "no 'station NAME' line", head="repo r ~/r\n")
        self.bad("", "maps no files")
        self.bad("fetch /a r:x\n", "unknown line 'fetch'")
        self.bad("copy /a q:x root:root 0644\n", "repo q is not declared")
        self.bad("copy /a r:/etc/x root:root 0644\n", "relative to the repo")
        self.bad("copy /a r:../x root:root 0644\n", "relative to the repo")
        self.bad("copy /a x root:root 0644\n", "REPO:PATH")
        self.bad("copy /a r:x root 0644\n", "USER:GROUP")
        self.bad("copy /a r:x root:root rw\n", "octal")
        self.bad("copy a r:x root:root 0644\n", "absolute")
        self.bad("copy /a r:x root:root\n", "'copy RUNNING-PATH")
        self.bad("copy /a r:x root:root 0644\nlocal /a\n", "mapped twice")
        self.bad("run r:x\nrun r:x\n", "mapped twice")
        self.bad("build = r:x me:me 0755\n", "in-place build takes no owner")
        self.bad("build /a r:x\n", "copied build needs USER:GROUP MODE")
        self.bad("repo r ~/r\nrun r:x\n", "repo r named twice")
        self.bad("local /a\n", "repo path must be absolute", head="station s1\nrepo r rel/path\n")

    def test_make_and_retire(self):
        m = self.parse("make r cmake . build ale-rx appc_rx\n"
                       "make r npm apps/web\n"
                       "retire user ale-world.path\n"
                       "retire system old.service\n"
                       "local /etc/x\n")
        self.assertEqual([(x["recipe"], x["args"]) for x in m["makes"]],
                         [("cmake", [".", "build", "ale-rx", "appc_rx"]), ("npm", ["apps/web"])])
        self.assertEqual([(x["scope"], x["unit"]) for x in m["retired"]],
                         [("user", "ale-world.path"), ("system", "old.service")])
        self.bad("make q npm web\nlocal /a\n", "REPO declared above")
        self.bad("make r make all\nlocal /a\n", "'make REPO npm DIR'")
        self.bad("make r cmake . build\nlocal /a\n", "'make REPO npm DIR'")
        self.bad("make r npm a b\nlocal /a\n", "'make REPO npm DIR'")
        self.bad("make r npm ../web\nlocal /a\n", "relative to the repo")
        self.bad("make r cmake /src build t\nlocal /a\n", "relative to the repo")
        self.bad("retire session x.service\nlocal /a\n", "'retire user|system UNIT'")
        self.bad("retire user a;b\nlocal /a\n", "'retire user|system UNIT'")

    def test_when_prefix(self):
        m = self.parse("when r:third_party/part make r cmake third_party/part build/part t\n"
                       "make r npm apps/web\n"
                       "when r:third_party/part build ~/lib/p.so r:build/part/p.so me:me 0755\n"
                       "build = r:build/c\n")
        self.assertEqual([x.get("when") for x in m["makes"]], [("r", "third_party/part"), None])
        self.assertEqual({x["src"]: x.get("when") for x in m["entries"]},
                         {"build/part/p.so": ("r", "third_party/part"), "build/c": None})
        self.bad("when r:x copy /a r:x root:root 0644\n", "'when REPO:DIR make ...'")
        self.bad("when r:x\nlocal /a\n", "'when REPO:DIR make ...'")
        self.bad("when x make r npm web\nlocal /a\n", "'when REPO:DIR make ...'")
        self.bad("when q:x make r npm web\nlocal /a\n", "repo q is not declared")
        self.bad("when r:../x make r npm web\nlocal /a\n", "relative to the repo")
        self.bad("when r:/x make r npm web\nlocal /a\n", "relative to the repo")

    def test_recipes_run_at_nice_19(self):
        cos = {"r": type("C", (), {"path": "/co"})()}
        npm = ds.make_cmds({"repo": "r", "recipe": "npm", "args": ["apps/web"]}, cos)
        self.assertEqual(npm, [(["nice", "-n", "19", "npm", "ci", "--no-audit", "--no-fund"], "/co/apps/web"),
                               (["nice", "-n", "19", "npm", "run", "build"], "/co/apps/web")])
        cm = ds.make_cmds({"repo": "r", "recipe": "cmake", "args": [".", "build", "ale-rx", "appc_rx"]}, cos)
        self.assertEqual(cm[0][0], ["nice", "-n", "19", "cmake", "-S", "/co", "-B", "/co/build",
                                    "-DCMAKE_BUILD_TYPE=Release"])
        self.assertEqual(cm[1][0][:6], ["nice", "-n", "19", "cmake", "--build", "/co/build"])
        self.assertEqual(cm[1][0][-3:], ["--target", "ale-rx", "appc_rx"])
        self.assertEqual(ds.make_dirs({"repo": "r", "recipe": "npm", "args": ["apps/web"]}, cos),
                         ("/co/apps/web", "/co/apps/web/dist"))

    def test_unit_lines(self):
        m = self.parse("run r:tools/a.py\n"
                       "copy /usr/lib/x/b.py r:tools/b.py root:root 0644\n"
                       "local ~/.config/u.service\n"
                       "unit system a.service r:tools/a.py /usr/lib/x/b.py\n"
                       "unit system a.service ~/.config/u.service r:tools/a.py\n"
                       "unit user b.service r:tools/a.py\n")
        self.assertEqual(m["units"], [
            {"scope": "system", "unit": "a.service",
             "files": ["/home/station/r/tools/a.py", "/usr/lib/x/b.py", "/home/station/.config/u.service"],
             "job": False},
            {"scope": "user", "unit": "b.service", "files": ["/home/station/r/tools/a.py"], "job": False}])
        self.bad("local /a\nunit system a.service /b\n", "/b is not a mapped running file")
        self.bad("local /a\nunit system a.service q:x\n", "repo q is not declared")
        self.bad("local /a\nunit session a.service /a\n", "'unit user|system UNIT FILE...'")
        self.bad("local /a\nunit system a.service\n", "'unit user|system UNIT FILE...'")

    def test_present_lines(self):
        m = self.parse("local /etc/a\npresent /etc/greybeard-ale/x.env root:user 0640\n")
        self.assertEqual(m["present"], [{"run": "/etc/greybeard-ale/x.env", "owner": "root", "group": "user",
                                         "mode": 0o640, "optional": False, "line": "t.map:4"}])
        self.bad("local /a\npresent /etc/x root 0640\n", "'present RUNNING-PATH USER:GROUP MODE [optional]'")
        self.bad("local /a\npresent /etc/x root:root 0640 maybe\n", "[optional]'")
        m = self.parse("local /etc/a\npresent /etc/tx root:root 0644 optional\n")
        self.assertTrue(m["present"][0]["optional"])
        self.bad("local /a\npresent /etc/x root:user rw\n", "octal")
        self.bad("local /a\npresent /a root:root 0640\n", "mapped twice")

    def test_a_remote_key_line_is_the_one_allow_listed_key_in_range(self):
        """Alex, 2026-12-01: the Pi's PTT lead. A key line on a remote sets PTT_LEAD_MS in a present station.env, a
        whole number of ms from 50 to 500; nothing else (docs/deploy-station.md, "The DRAWS Pi")."""
        head = ("station s1\nrepo r ~/r\nremote pi ~/.config/up.env PI_HOST PI_OPTS\n"
                "local /a\npresent pi:/etc/draws-station/station.env root:root 0644\npresent pi:/etc/other.env root:root 0644\n")
        m = ds.parse_map(head + "key pi:/etc/draws-station/station.env PTT_LEAD_MS 100\n", self.HOME, "t.map")
        self.assertEqual(m["remote_keys"], [{"run": "pi:/etc/draws-station/station.env", "key": "PTT_LEAD_MS",
                                             "value": "100", "line": "t.map:7"}])
        self.assertEqual(m["keys"], [])

        def bad(body, words):
            with self.assertRaises(ds.MapError) as cm:
                ds.parse_map(head + body, self.HOME, "t.map")
            self.assertIn(words, str(cm.exception))
        for k in ("PTT_TAIL_MS", "TX_ENABLE_FILE", "DRAWS_PORT", "ptt_lead_ms"):
            bad(f"key pi:/etc/draws-station/station.env {k} 100\n", "sets only PTT_LEAD_MS in station.env")
        bad("key pi:/etc/other.env PTT_LEAD_MS 100\n", "sets only PTT_LEAD_MS in station.env")
        for v in ("49", "501", "1e2", "-100", "100ms", "abc"):
            bad(f"key pi:/etc/draws-station/station.env PTT_LEAD_MS {v}\n", "a whole number of ms from 50 to 500")
        for v in ("50", "500"):
            ds.parse_map(head + f"key pi:/etc/draws-station/station.env PTT_LEAD_MS {v}\n", self.HOME, "t.map")
        bad("key pi:/etc/x/station.env PTT_LEAD_MS 100\n", "is not a present line's file")
        bad("key pi:/etc/draws-station/station.env PTT_LEAD_MS 100\nkey pi:/etc/draws-station/station.env PTT_LEAD_MS 90\n",
            "set twice")

    def test_remote_lines(self):
        head = "station s1\nrepo r ~/r\nremote pi ~/.config/up.env PI_HOST PI_OPTS\n"
        m = ds.parse_map(head + "copy pi:/usr/local/bin/x r:bin/x root:root 0755\n"
                                "local pi:/usr/local/bin/y\n"
                                "present pi:/etc/s.env root:root 0644\n"
                                "present pi:/etc/tx root:root 0644 optional\n"
                                "unit system pi:a.service pi:/usr/local/bin/x pi:/etc/s.env\n",
                         self.HOME, "t.map")
        self.assertEqual(m["remotes"], {"pi": {"name": "pi", "env": "/home/station/.config/up.env",
                                               "host_var": "PI_HOST", "opts_var": "PI_OPTS"}})
        self.assertEqual([e["run"] for e in m["entries"]], ["pi:/usr/local/bin/x", "pi:/usr/local/bin/y"])
        self.assertEqual([p["run"] for p in m["present"]], ["pi:/etc/s.env", "pi:/etc/tx"])
        self.assertEqual(m["units"], [{"scope": "system", "unit": "pi:a.service",
                                       "files": ["pi:/usr/local/bin/x", "pi:/etc/s.env"], "job": False}])

        def bad(body, words):
            with self.assertRaises(ds.MapError) as cm:
                ds.parse_map(head + body, self.HOME, "t.map")
            self.assertIn(words, str(cm.exception))
        bad("run pi:/x\n", "repo pi is not declared")
        bad("build pi:/x r:b root:root 0755\n", "cannot name a file on remote pi")
        bad("tree pi:/web r:dist root:root 0644\n", "cannot name a file on remote pi")
        bad("local /a\nremote pi ~/e A B\n", "already a repo or a remote")
        bad("local /a\nremote r ~/e A B\n", "already a repo or a remote")
        bad("local /a\nremote q ~/e A b-c\n", "'remote NAME ENVFILE HOST-VAR OPTS-VAR'")
        bad("local pi:/a\nunit user pi:a.service pi:/a\n", "a unit on remote pi is a system unit")
        bad("local pi:/a\nlocal /b\nunit system pi:a.service /b\n", "/b is not on remote pi")
        bad("local pi:/a\nlocal /b\nunit system a.service pi:/a\n", "pi:/a is not on the unit's host")
        bad("local /a\nunit system zz:a.service /a\n", "zz is not a declared remote")
        # a bare file there (the Pi's chrony allow file), and a unit that runs from it; never core.argv
        m = ds.parse_map(head + "bare pi:/etc/chrony/conf.d/lan.conf pi/allow.conf root:root 0644\n"
                                "unit system pi:chrony.service pi:/etc/chrony/conf.d/lan.conf\n", self.HOME, "t.map")
        self.assertEqual([(e["kind"], e["run"], e["src"]) for e in m["entries"]],
                         [("bare", "pi:/etc/chrony/conf.d/lan.conf", "pi/allow.conf")])
        bad("bare pi:/etc/systemd/system/c.service core.argv root:root 0644\n", "core.argv lands only on this host")

    def test_package_lines(self):
        """package NAME: a Debian package --fresh installs where it is missing (chrony); deploy never reads it."""
        self.assertEqual(self.parse("local /a\npackage chrony\npackage libfoo1.2+x\n")["packages"], ["chrony", "libfoo1.2+x"])
        self.assertEqual(self.parse("local /a\n")["packages"], [])
        self.bad("local /a\npackage chrony\npackage chrony\n", "package chrony is named twice")
        self.bad("local /a\npackage\n", "'package NAME'")
        self.bad("local /a\npackage Chrony\n", "'package NAME'")
        self.bad("local /a\npackage a;b\n", "'package NAME'")

    def test_enable_lines(self):
        m = self.parse("local /a\nenable system gale-roundtrip-start.path\nenable user x.timer\n")
        self.assertEqual([(e["scope"], e["unit"]) for e in m["enabled"]],
                         [("system", "gale-roundtrip-start.path"), ("user", "x.timer")])
        self.bad("local /a\nenable session x.path\n", "'enable user|system UNIT'")
        self.bad("local /a\nenable system a;b\n", "'enable user|system UNIT'")
        self.bad("local /a\nenable system x.path\nretire system x.path\n", "both enabled and retired")

    def test_job_lines(self):
        m = self.parse("run r:tools/a.py\nlocal /etc/u.service\n"
                       "job system rt.service r:tools/a.py\njob system rt.service /etc/u.service\n"
                       "unit system long.service r:tools/a.py\n")
        self.assertEqual([(u["unit"], u["job"], u["files"]) for u in m["units"]],
                         [("rt.service", True, ["/home/station/r/tools/a.py", "/etc/u.service"]),
                          ("long.service", False, ["/home/station/r/tools/a.py"])])
        self.bad("run r:a\nunit system x.service r:a\njob system x.service r:a\n", "both on a unit line and on a job line")
        self.bad("run r:a\njob system pi:x.service r:a\n", "'job user|system UNIT FILE...'")
        self.bad("run r:a\njob system x.service\n", "'job user|system UNIT FILE...'")

    def test_key_lines(self):
        """key RUNNING KEY VALUE: a setting --fresh makes in a local line's file; ~/ in VALUE is the home given."""
        m = self.parse("local ~/rx/gale-rx.conf\nbuild ~/bin/ale-link r:build/ale-link me:me 0755\n"
                       "key ~/rx/gale-rx.conf ale-link ~/bin/ale-link\nkey ~/rx/gale-rx.conf decode yes\n")
        self.assertEqual([(k["run"], k["key"], k["value"], k["line"]) for k in m["keys"]],
                         [("/home/station/rx/gale-rx.conf", "ale-link", "/home/station/bin/ale-link", "t.map:5"),
                          ("/home/station/rx/gale-rx.conf", "decode", "yes", "t.map:6")])
        self.assertEqual(self.parse("local /a\n")["keys"], [])
        self.bad("local /a\nkey /b ale-link /x\n", "/b is not a local line's file")
        self.bad("run r:a\nkey /home/station/r/a ale-link /x\n", "is not a local line's file")
        self.bad("local /a\nkey /a ale-link /x\nkey /a ale-link /y\n", "ale-link in /a is set twice")
        self.bad("local /a\nkey /a ale-link\n", "'key RUNNING-PATH KEY VALUE'")
        self.bad("local /a\nkey /a Ale-Link /x\n", "KEY lower case")
        self.bad("local /a\nkey /a ale-link a=b\n", "'key RUNNING-PATH KEY VALUE'")
        self.bad("local /a\nkey /a ale-link x y\n", "'key RUNNING-PATH KEY VALUE'")
        self.bad("local /a\nkey rel ale-link /x\n", "absolute")

    def test_tilde_is_the_home_given(self):
        m = ds.parse_map("station s\nrepo r ~/co\nlocal ~/.config/u.service\n", "/srv/h", "t")
        self.assertEqual(m["repos"]["r"], "/srv/h/co")
        self.assertEqual(m["entries"][0]["run"], "/srv/h/.config/u.service")


class ShippedMaps(unittest.TestCase):
    """deploy/stations/*.map: they parse, hold paths only, and cover what they run."""

    def setUp(self):
        isolate_station_files(self)

    def maps(self):
        names = sorted(f for f in os.listdir(STATIONS) if f.endswith(".map"))
        self.assertIn("gangleri.map", names)
        self.assertIn("har.map", names)
        return names

    def test_checkout_resolves_templates_at_target_commit_for_copy_and_verify(self):
        with tempfile.TemporaryDirectory() as repo:
            # Resolve tracked inputs from the target commit, including its config.
            isolate_station_files(self, repo)
            sh("git", "init", "-q", repo)
            for station in ("gangleri", "har"):
                src = f"deploy/units/gale-rx-payload-tx-{station}.conf"
                write(os.path.join(repo, src), read(os.path.join(EXAMPLE, src)))
                src = f"deploy/units/gale-rx-{station}.service"
                write(os.path.join(repo, src), read(os.path.join(EXAMPLE, src)))
            write(os.path.join(repo, ds.CONFIG), json.dumps(CONFIG))
            sh("git", "add", ".", cwd=repo)
            sh("git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
               "commit", "-qm", "fixture", cwd=repo)
            write(os.path.join(repo, ds.CONFIG), "{}")
            checkout = ds.Checkout(repo)
            for station in ("gangleri", "har"):
                src = f"deploy/units/gale-rx-payload-tx-{station}.conf"
                data = checkout.blob(src)
                self.assertIn(f"/home/{CONFIG[station + '_user']}/{CONFIG[station + '_bin']}/appc_tx".encode(), data)
                self.assertEqual(checkout.blob_sha256(src), ds.sha256_bytes(data))
                src = f"deploy/units/gale-rx-{station}.service"
                rendered = ds.render(read(os.path.join(EXAMPLE, src)), CONFIG).encode()
                self.assertEqual(checkout.blob_sha256(src), ds.sha256_bytes(rendered))

    def test_scanner_maps_track_the_input_selector(self):
        for name in self.maps():
            manifest = ds.parse_map(ds.load_map(os.path.join(STATIONS, name), CONFIG), "/home/u", name)
            running = {entry["src"]: entry["run"] for entry in manifest["entries"]
                       if entry["kind"] == "run" and entry["repo"] == "greybeard-ale"}
            launcher = running.get("scripts/ale_scan_gangleri.sh")
            if launcher is None:
                continue
            with self.subTest(map=name):
                self.assertIn("tools/sdr_input.py", running)
                for unit in manifest["units"]:
                    if launcher in unit["files"]:
                        self.assertIn(running["tools/sdr_input.py"], unit["files"])

    def test_parse_and_name_their_station(self):
        for n in self.maps():
            with self.subTest(map=n):
                m = ds.parse_map(ds.load_map(os.path.join(STATIONS, n), CONFIG), "/home/u", n)
                self.assertEqual(m["station"], n[:-4])
                for repo in ("greybeard-guide-agent", "mars-suite"):
                    self.assertEqual(m["repos"][repo], f"/home/u/{repo}")

    def test_field_guides_are_copies_under_each_web_root(self):
        for name in ("gangleri.map", "har.map"):
            m = ds.parse_map(ds.load_map(os.path.join(STATIONS, name), CONFIG), "/home/u", name)
            root = next(e["run"] for e in m["entries"] if e["src"] == "apps/gale-web/dist")
            for file in ("NIFOG-2.02-2025-01.pdf", "AUXFOG-1.1.pdf"):
                with self.subTest(map=name, file=file):
                    row = next(e for e in m["entries"] if e["run"] == f"{root}/references/{file}")
                    self.assertEqual((row["kind"], row["repo"], row["src"]),
                                     ("copy", "greybeard-ale", f"docs/references/cisa/{file}"))

    def test_paths_only(self):
        # A frequency, a serial or a long number has no place in a map: allow modes and the NIFOG edition date.
        for n in self.maps():
            text = ds.load_map(os.path.join(STATIONS, n), CONFIG)
            for line in text.splitlines():
                body = line.split("#", 1)[0]
                body = re.sub(r"\s0[0-7]{3}(\s+optional)?\s*$", "", body)  # the mode column
                body = body.replace("/NIFOG-2.02-2025-01.pdf", "/NIFOG.pdf")
                with self.subTest(map=n, line=line):
                    self.assertNotRegex(body, r"(?<![\w.])\d{4,}(?![\w])")
                    self.assertNotRegex(body, r"\d+\.\d{3,}")
                    self.assertNotRegex(body, r"(?i)password|token|secret|\.key\b")

    def test_sources_exist_at_this_checkout(self):
        # Every source is tracked or has a mirrored example.
        tracked = set(subprocess.run(["git", "-C", REPO, "ls-files"], capture_output=True,
                                     text=True, check=True).stdout.split())
        tracked.update(rel for rel in ds.sf.FILES if os.path.isfile(os.path.join(EXAMPLE, rel)))
        retired = set()
        for n in self.maps():
            m = ds.parse_map(ds.load_map(os.path.join(STATIONS, n), CONFIG), "/home/u", n)
            for e in m["entries"]:
                if e["repo"] == "greybeard-ale" and e["kind"] in ("copy", "run") and e["src"] not in retired:
                    with self.subTest(map=n, src=e["src"]):
                        self.assertIn(e["src"], tracked)

    def test_gangleri_gale_key_copy_is_whole(self):
        """#34: the installed gale-key carries gale_key.py and every tools module it imports."""
        m = ds.parse_map(ds.load_map(os.path.join(STATIONS, "gangleri.map"), CONFIG), "/home/u", "gangleri.map")
        lib = "/usr/local/lib/greybeard-ale"
        copies = {os.path.basename(e["run"]): e["src"] for e in m["entries"]
                  if e["kind"] == "copy" and os.path.dirname(e["run"]) == lib}
        tools = os.path.join(REPO, "tools")
        local = {f[:-3] for f in os.listdir(tools) if f.endswith(".py")}
        todo, seen = ["gale_key"], set()
        while todo:
            mod = todo.pop()
            if mod in seen:
                continue
            seen.add(mod)
            for node in ast.walk(ast.parse(read(os.path.join(tools, mod + ".py")))):
                names = []
                if isinstance(node, ast.Import):
                    names = [a.name.split(".")[0] for a in node.names]
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    names = [node.module.split(".")[0]]
                todo += [x for x in names if x in local]
        self.assertIn("services", seen)
        for mod in sorted(seen):
            with self.subTest(module=mod):
                self.assertEqual(copies.get(mod + ".py"), f"tools/{mod}.py")

    def test_each_station_builds_what_it_copies(self):
        """Every greybeard-ale and core (phoenix_nest_mars) build and tree source on a station is the output
        of one of its make lines (#36: Har too; the core, so --fresh builds what is merged)."""
        for n in ("gangleri.map", "har.map"):
            m = ds.parse_map(ds.load_map(os.path.join(STATIONS, n), CONFIG), "/home/u", n)
            cos = {r: type("C", (), {"path": p})() for r, p in m["repos"].items()}
            outs = [ds.make_dirs(mk, cos)[1] for mk in m["makes"]]
            self.assertIn("/home/u/greybeard-ale/apps/gale-web/dist", outs)
            core = [mk for mk in m["makes"] if mk["repo"] == "phoenix_nest_mars"]
            self.assertEqual([(mk["recipe"], mk["args"][0], mk["args"][2:]) for mk in core],
                             [("cmake", "src/appliance-core", ["appliance-core"])], n)
            self.assertEqual([(repo, src, directory) for repo, src, directory, _ in m["service_checks"]],
                             [(core[0]["repo"], f'{core[0]["args"][1]}/appliance-core',
                               "/etc/greybeard-ale/services")], n)
            for e in m["entries"]:
                if e["kind"] in ("build", "tree") and e["repo"] in ("greybeard-ale", "phoenix_nest_mars"):
                    src = os.path.join(m["repos"][e["repo"]], e["src"])
                    with self.subTest(map=n, src=src):
                        self.assertTrue(any(src == o or src.startswith(o + "/") for o in outs), src)
        g = ds.parse_map(ds.load_map(os.path.join(STATIONS, "gangleri.map"), CONFIG), "/home/u", "gangleri.map")
        self.assertEqual({u["unit"] for u in g["retired"]}, {"ale-world.path", "ale-world-restart.service"})

    def test_gangleri_installs_the_round_trip_units(self):
        """Test protocol item 9: two oneshot units, copied as root 0644, never enabled; their env
        file is checked for owner and mode only."""
        m = ds.parse_map(ds.load_map(os.path.join(STATIONS, "gangleri.map"), CONFIG), "/home/stationa", "gangleri.map")
        copies = {e["run"]: e for e in m["entries"] if e["kind"] == "copy"}
        for name in ("gale-roundtrip.service", "gale-roundtrip-preflight.service"):
            with self.subTest(unit=name):
                e = copies[f"/etc/systemd/system/{name}"]
                self.assertEqual((e["src"], e["owner"], e["group"], e["mode"]),
                                 (f"deploy/units/{name}", "root", "root", 0o644))
                text = ds.render(read(os.path.join(EXAMPLE, "deploy", "units", name)), CONFIG)
                self.assertNotRegex(text, r"(?m)^\[Install\]")  # it can never be enabled
                self.assertNotRegex(text, r"(?m)^Restart=")
                for line in ("Type=oneshot", "User=stationa", "StateDirectory=gale-roundtrip",
                             "StateDirectoryMode=0755", "UMask=0022", "WorkingDirectory=/home/stationa/greybeard-ale",
                             "EnvironmentFile=/etc/greybeard-ale/gale-roundtrip.env"):
                    self.assertRegex(text, r"(?m)^" + re.escape(line) + r"$")
                self.assertRegex(text, r"(?m)^Environment=HOME=/home/stationa$")
                self.assertRegex(text, r"(?m)^TimeoutStartSec=\S+$")
                ex = re.search(r"(?m)^ExecStart=(.*)$", text).group(1).split()
                self.assertEqual(ex[:3], ["/usr/bin/python3", "-I", "/home/stationa/greybeard-ale/tools/agent_walk.py"])
                self.assertEqual(ex[3:], ["t3"] if name == "gale-roundtrip.service"
                                 else ["t2", "--summary-dir", "/var/lib/gale-roundtrip", "--stem", "preflight"])
                # on demand: named by its own job line, never by a long-running unit's
                self.assertNotIn(f"/etc/systemd/system/{name}", {f for u in m["units"] if not u["job"] for f in u["files"]})
        # the env file holds addresses: a bare file (ROADMAP 4.1 rule 12), written only by --fresh, recorded by name only
        env = [e for e in m["entries"] if e["run"] == "/etc/greybeard-ale/gale-roundtrip.env"]
        self.assertEqual([(e["kind"], e["src"], e["owner"], e["group"], e["mode"]) for e in env],
                         [("bare", "test/gale-roundtrip.env", "root", "stationa", 0o640)])

    def test_har_maps_the_draws_pi(self):
        """The 857Draws unit: every file of stations/draws-pi the Pi runs is copied from Har's
        draws checkout, as root with the install block's modes; its station-only files are
        present-only (tx-enabled optional); the map holds no address."""
        text = ds.load_map(os.path.join(STATIONS, "har.map"), CONFIG)
        m = ds.parse_map(text, "/home/stationb", "har.map")
        self.assertEqual(m["repos"]["draws"], "/home/stationb/draws-pi-src")
        self.assertEqual(m["remotes"]["pi"], {"name": "pi", "env": "/home/stationb/.config/draws-station/upstream.env",
                                              "host_var": "DRAWS_PI_HOST", "opts_var": "DRAWS_PI_SSH_OPTS"})
        pi = {e["run"][3:]: e for e in m["entries"] if e["run"].startswith("pi:")}
        want = {f"/usr/local/bin/{b}": (f"bin/{b}", 0o755) for b in
                ("draws-txwav", "draws-txplay", "draws-ptt", "draws-setfreq", "draws-rtp", "draws-rxrec", "draws-findcat",
                 "draws-findport")}
        want.update({f"/etc/systemd/system/{u}": (f"systemd/{u}", 0o644) for u in
                     ("draws-ptt-safe.service", "draws-rtpsend.service", "draws-rxrec.service", "rigctld-draws.service",
                      "draws-txplay.service")})
        want.update({"/etc/asound.conf": ("alsa/asound.conf", 0o644), "/etc/default/gpsd": ("config/gpsd", 0o644),
                     "/etc/chrony/conf.d/draws.conf": ("config/chrony-draws.conf", 0o644),
                     "/etc/draws-station/rtp.env": ("config/rtp.env", 0o644)})
        for path, (src, mode) in want.items():
            with self.subTest(path=path):
                e = pi[path]
                self.assertEqual((e["kind"], e["repo"], e["src"], e["owner"], e["group"], e["mode"]),
                                 ("copy", "draws", f"stations/draws-pi/{src}", "root", "root", mode))
        inventory = "/usr/local/lib/greybeard-ale/alsa_inventory.py"
        self.assertEqual(set(pi) - set(want), {
            "/usr/local/bin/draws-txmeter", "/etc/chrony/conf.d/station-lan.conf", inventory,
        })
        audio = pi[inventory]
        self.assertEqual((audio["kind"], audio["repo"], audio["src"], audio["owner"], audio["mode"]),
                         ("copy", "greybeard-ale", "tools/alsa_inventory.py", "root", 0o644))
        self.assertEqual(pi["/usr/local/bin/draws-txmeter"]["kind"], "local")
        pres = {p["run"]: (p["owner"], p["group"], p["mode"], p["optional"]) for p in m["present"]}
        self.assertEqual(pres["pi:/etc/draws-station/tx-enabled"], ("root", "root", 0o644, True))
        self.assertEqual(pres["pi:/etc/draws-station/station.env"], ("root", "root", 0o644, False))
        self.assertEqual(pres["pi:/etc/draws-station/channels"], ("root", "audio", 0o640, False))
        # Har's login to the Pi and the Pi's pinned host key are bare files, written by --fresh (the wired address)
        self.assertNotIn("/home/stationb/.config/draws-station/upstream.env", pres)
        bare = {e["run"]: (e["src"], e["owner"], e["group"], e["mode"]) for e in m["entries"] if e["kind"] == "bare"}
        self.assertEqual(bare["/home/stationb/.config/draws-station/upstream.env"],
                         ("draws/upstream.env", "stationb", "stationb", 0o644))
        self.assertEqual(bare["/home/stationb/.config/draws-station/pi_known_hosts"],
                         ("draws/pi_known_hosts", "stationb", "stationb", 0o644))
        # the held transmit device (Alex, 2026-12-01) is long-running: its unit lists its program, the settings it reads
        # and its unit file
        tp = next(u for u in m["units"] if u["unit"] == "pi:draws-txplay.service")
        self.assertEqual(set(tp["files"]), {"pi:/usr/local/bin/draws-txplay", "pi:/etc/draws-station/station.env",
                                            "pi:/etc/asound.conf", "pi:/etc/systemd/system/draws-txplay.service"})
        # the transmit helpers start for each job: in no unit line
        for u in m["units"]:
            for f in ("pi:/usr/local/bin/draws-txwav", "pi:/usr/local/bin/draws-ptt", "pi:/etc/draws-station/tx-enabled"):
                self.assertNotIn(f, u["files"], u["unit"])

    def test_each_station_takes_its_time_from_the_pi(self):
        """Alex, 2026-12-01: "The station Pi should be disciplined by gpsd with PPS, and both stations should take their
        time from it." Each station: chrony installed by --fresh (a package line), its server line a bare file, chrony
        restarted when it changes; on Har, the Pi's allow file a bare file there, the Pi's chrony restarted the same way."""
        for n, home in (("gangleri.map", "/home/stationa"), ("har.map", "/home/stationb")):
            m = ds.parse_map(ds.load_map(os.path.join(STATIONS, n), CONFIG), home, n)
            with self.subTest(map=n):
                self.assertEqual(m["packages"], ["chrony"])
                bare = {e["run"]: e for e in m["entries"] if e["kind"] == "bare"}
                e = bare["/etc/chrony/conf.d/greybeard-timesync.conf"]
                self.assertEqual((e["src"], e["owner"], e["group"], e["mode"]), ("chrony/timesync.conf", "root", "root", 0o644))
                u = next(u for u in m["units"] if u["unit"] == "chrony.service")
                self.assertEqual((u["scope"], u["files"]), ("system", ["/etc/chrony/conf.d/greybeard-timesync.conf"]))
        m = ds.parse_map(ds.load_map(os.path.join(STATIONS, "har.map"), CONFIG), "/home/stationb", "har.map")
        e = next(e for e in m["entries"] if e["run"] == "pi:/etc/chrony/conf.d/station-lan.conf")
        self.assertEqual((e["kind"], e["src"], e["owner"], e["mode"]), ("bare", "pi/chrony-allow.conf", "root", 0o644))
        u = next(u for u in m["units"] if u["unit"] == "pi:chrony.service")
        self.assertEqual(set(u["files"]), {"pi:/etc/chrony/conf.d/draws.conf", "pi:/etc/chrony/conf.d/station-lan.conf"})

    def test_gangleri_lands_its_lan_conf(self):
        """Gangleri's fixed LAN address (Alex, 2026-12-03: "USE THE LAN") is a bare file: station-setup reads it at
        /etc/greybeard-ale/lan.conf. Written only by --fresh, recorded by name, never read or hashed by a deploy."""
        m = ds.parse_map(ds.load_map(os.path.join(STATIONS, "gangleri.map"), CONFIG), "/home/stationa", "gangleri.map")
        e = [e for e in m["entries"] if e["run"] == "/etc/greybeard-ale/lan.conf"]
        self.assertEqual([(e["kind"], e["src"], e["owner"], e["group"], e["mode"]) for e in e],
                         [("bare", "network/lan.conf", "root", "root", 0o644)])
        # no unit runs from it: changing it restarts nothing (station-setup applies it)
        self.assertNotIn("/etc/greybeard-ale/lan.conf", {f for u in m["units"] for f in u["files"]})

    def test_no_map_holds_an_address(self):
        for n in ("gangleri.map", "har.map"):
            text = ds.load_map(os.path.join(STATIONS, n), CONFIG)
            with self.subTest(map=n):
                self.assertNotRegex(text, r"\b\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}\b")
                self.assertNotRegex(text, r"[A-Za-z0-9_.-]+@[A-Za-z0-9_.-]+")

    def test_gangleri_installs_the_round_trip_start_route(self):
        """The kiosk's Run test (core #8): a path unit, enabled, on /run/gale-roundtrip/start; a
        tmpfiles entry for /run/gale-roundtrip, the core's user (stationa), 0770; the service removes the
        trigger first, and a missing one never fails the run."""
        m = ds.parse_map(ds.load_map(os.path.join(STATIONS, "gangleri.map"), CONFIG), "/home/stationa", "gangleri.map")
        copies = {e["run"]: e for e in m["entries"] if e["kind"] == "copy"}
        for run, src in (("/etc/systemd/system/gale-roundtrip-start.path", "deploy/units/gale-roundtrip-start.path"),
                         ("/etc/tmpfiles.d/gale-roundtrip.conf", "deploy/units/gale-roundtrip.tmpfiles")):
            e = copies[run]
            self.assertEqual((e["src"], e["owner"], e["group"], e["mode"]), (src, "root", "root", 0o644))
        self.assertIn(("system", "gale-roundtrip-start.path"), [(e["scope"], e["unit"]) for e in m["enabled"]])
        self.assertIn(("/run/gale-roundtrip", "stationa", "stationa", 0o770),
                      [(p["run"], p["owner"], p["group"], p["mode"]) for p in m["present"]])
        path = read(os.path.join(EXAMPLE, "deploy", "units", "gale-roundtrip-start.path"))
        self.assertRegex(path, r"(?m)^PathExists=/run/gale-roundtrip/start$")
        self.assertRegex(path, r"(?m)^Unit=gale-roundtrip\.service$")
        self.assertRegex(path, r"(?m)^\[Install\]\nWantedBy=paths\.target$")
        tmp = [ln for ln in ds.render(read(os.path.join(EXAMPLE, "deploy", "units", "gale-roundtrip.tmpfiles")), CONFIG).splitlines()
               if ln and not ln.startswith("#")]
        self.assertEqual([ln.split() for ln in tmp], [["d", "/run/gale-roundtrip", "0770", "stationa", "stationa", "-"]])
        svc = read(os.path.join(EXAMPLE, "deploy", "units", "gale-roundtrip.service"))
        self.assertRegex(svc, r"(?m)^ExecStartPre=-/bin/rm -f /run/gale-roundtrip/start\nExecStart=")
        self.assertNotRegex(svc, r"(?m)^\[Install\]")  # the service itself is still never enabled
        self.assertNotIn("ExecStartPre", read(os.path.join(EXAMPLE, "deploy", "units", "gale-roundtrip-preflight.service")))
        har = ds.parse_map(ds.load_map(os.path.join(STATIONS, "har.map"), CONFIG), "/home/stationb", "har.map")
        self.assertEqual([e["unit"] for e in har["enabled"]],
                         ["run-greybeard-tx.mount", "gale-appa-tx.service", "greybeard-health.timer"],
                         "no round trip start route (the RAM outbox's mount, issue #98, the transmitter and the "
                         "health sampler only)")
        self.assertFalse([e for e in har["entries"] if "gale-roundtrip" in e["run"]])
    def test_gangleri_maps_the_round_trip_harness(self):
        """#39: the runner, the deploy check its preflight runs, and the Playwright round trip t3 runs
        (its config and every tracked file of e2e-roundtrip/) are checkout-run files; both round-trip
        units are job lines over what each runs."""
        m = ds.parse_map(ds.load_map(os.path.join(STATIONS, "gangleri.map"), CONFIG), "/home/stationa", "gangleri.map")
        co = "/home/stationa/greybeard-ale"
        rt = subprocess.run(["git", "-C", REPO, "ls-files", "apps/gale-web/e2e-roundtrip"], capture_output=True,
                            text=True, check=True).stdout.split()
        self.assertTrue(rt)
        # agent_walk.py imports ale_leg.py, standing_leg.py, rlsu_leg.py (and its ale_off.py), emcon_leg.py, emcon_start.py, power_primitive.py, frontend_leg.py and frames_tap.py inside its functions, and
        # ale_leg.py imports fresh_station.py (#107)
        both = ["tools/agent_walk.py", "tools/harness_preflight.py", "tools/station_read.py", "tools/t1_inputs.py",
                "tools/ale_leg.py", "tools/fresh_station.py", "tools/standing_leg.py",
                "tools/rlsu_leg.py", "tools/ale_off.py", "tools/emcon_leg.py", "tools/emcon_start.py",
                "tools/power_primitive.py", "tools/frontend_leg.py", "tools/load_guard.py", "tools/frames_tap.py",
                "tools/link_quality.py", "tools/mode_table.py", "tools/test_slot.py", "scripts/deploy_station.sh", "tools/deploy_station.py"]
        sheets = subprocess.run(["git", "-C", REPO, "ls-files", "apps/gale-web/sheets", "apps/gale-web/lang"],
                                capture_output=True, text=True, check=True).stdout.split()
        self.assertTrue(sheets)
        both += ["tools/gale_sheet.py", "apps/gale-web/src/sheet.ts"] + sheets
        t3 = both + ["apps/gale-web/playwright.roundtrip.config.ts"] + rt
        runs = {e["run"] for e in m["entries"] if e["kind"] == "run"}
        jobs = {u["unit"]: u for u in m["units"] if u["job"]}
        self.assertEqual(set(jobs), {"gale-roundtrip.service", "gale-roundtrip-preflight.service"})
        for name, files in (("gale-roundtrip.service", t3), ("gale-roundtrip-preflight.service", both)):
            want = [f"{co}/{f}" for f in files] + [f"/etc/systemd/system/{name}", "/etc/greybeard-ale/gale-roundtrip.env"]
            with self.subTest(unit=name):
                self.assertEqual(sorted(jobs[name]["files"]), sorted(want))
                for f in files:
                    self.assertIn(f"{co}/{f}", runs)
        start = next(u for u in m["units"] if u["unit"] == "gale-roundtrip-start.path")
        self.assertFalse(start["job"])

    def test_har_tracks_the_periodic_ale_catchup(self):
        home = "/home/u"
        checkout = f"{home}/greybeard-ale"
        unit_dir = f"{home}/.config/systemd/user"
        manifest = ds.parse_map(ds.load_map(os.path.join(STATIONS, "har.map"), CONFIG), home, "har.map")
        entries = {entry["run"]: entry["kind"] for entry in manifest["entries"]}
        script = f"{checkout}/scripts/ale_catchup_station.sh"
        service = f"{unit_dir}/ale-catchup.service"
        timer = f"{unit_dir}/ale-catchup.timer"
        for path, kind in ((script, "run"), (service, "local"), (timer, "local")):
            with self.subTest(path=path):
                self.assertEqual(entries.get(path), kind)
        units = {(u["scope"], u["unit"]): u for u in manifest["units"]}
        catchup = units["user", "ale-catchup.service"]
        self.assertTrue(catchup["job"])
        self.assertEqual(set(catchup["files"]), {service, script, f"{checkout}/scripts/lib_store.sh",
                                                f"{checkout}/tools/scan_set.py", f"{checkout}/tools/store_catchup.py"})
        timer_unit = units["user", "ale-catchup.timer"]
        self.assertFalse(timer_unit["job"])
        self.assertEqual(timer_unit["files"], [timer])

    def test_each_station_builds_ale_link_and_fresh_names_it_in_gale_rx_conf(self):
        """ROADMAP stage 4: each station builds ale-link (src/ale_link.cpp) and copies it beside the decoder's
        binaries; --fresh sets gale-rx.conf's ale-link to that copy (docs/station-controller.md, "ALE link
        control"), and gale-rx, which runs it as its child, is restarted when it changes."""
        for station in ("gangleri", "har"):
            n = station + ".map"
            home = f"/home/{CONFIG[station + '_user']}"
            run = f"{home}/{CONFIG[station + '_bin']}/ale-link"
            m = ds.parse_map(ds.load_map(os.path.join(STATIONS, n), CONFIG), home, n)
            with self.subTest(map=n):
                mk = [x for x in m["makes"] if x["repo"] == "greybeard-ale" and x["recipe"] == "cmake" and x["args"][:2] == [".", "build"]]
                self.assertEqual(len(mk), 1)
                self.assertIn("ale-link", mk[0]["args"][2:])
                self.assertIn("ale-scan", mk[0]["args"][2:])
                cmds = ds.make_cmds(mk[0], {"greybeard-ale": type("Checkout", (), {"path": "/co"})()})
                self.assertIn("-DGALE_RTLSDR=OFF", cmds[0][0])
                e = {x["run"]: x for x in m["entries"]}[run]
                self.assertEqual((e["kind"], e["repo"], e["src"], e["mode"]), ("build", "greybeard-ale", "build/ale-link", 0o755))
                conf = f"{home}/.local/share/greybeard-ale/private/rx-sched/gale-rx.conf"
                # Har's radio is the 857Draws unit: its orders ride one held-open ssh connection
                # (docs/station-controller.md, "A radio head")
                # Har's radio head writes its bursts for draws-send in the RAM outbox (issue #98)
                more = [(conf, "draws-ssh-hold", "yes"),
                        (conf, "unit-spool", "/run/greybeard/tx/unit-tx")] if n == "har.map" else []
                lag = [(conf, "defer-lag-s", "30"), (conf, "scanner-lag-file", "%t/ale-scan.lag.json"),
                       (conf, "recorded-decode-worker", "no"),
                       (conf, "recorded-decode-services", "example")]
                node = run[:-len("ale-link")] + "s5066-node"  # the 5066 node beside it, on the radio (step 3)
                arq = [(conf, "s5066-node", node), (conf, "s5066-air", "radio"),
                       (conf, "appa-tx-spool", "/run/greybeard/tx/appa-tx/spool.wav")]
                self.assertEqual([(k["run"], k["key"], k["value"]) for k in m["keys"]], [(conf, "ale-link", run)] + arq + lag + more)
                rx = next(u for u in m["units"] if u["unit"] == "gale-rx.service")
                self.assertIn(run, rx["files"])
                self.assertIn(conf, rx["files"])

    def test_each_kiosk_runs_from_the_gale_web_it_serves(self):
        """Choice 6, 2026-12-01: a kiosk page never reloads itself, so after a deploy replaced gale-web the kiosk kept
        the build it loaded at its start, and verify and --fresh never saw it. The served gale-web is on the kiosk's
        unit lines: verify names the kiosk to restart, and --fresh restarts it (unit_check)."""
        for n, home, web in (("gangleri.map", "/home/stationa", "/opt/gale/web"),
                             ("har.map", "/home/stationb", "/home/stationb/greybeard-ale/apps/gale-web/dist")):
            m = ds.parse_map(ds.load_map(os.path.join(STATIONS, n), CONFIG), home, n)
            with self.subTest(map=n):
                self.assertIn(web, {e["run"] for e in m["entries"] if e["kind"] == "tree"})
                kiosk = next(u for u in m["units"] if u["unit"] == "gale-kiosk.service")
                self.assertIn(web, kiosk["files"])

    def test_a_web_tree_replaced_after_the_kiosk_started_names_the_kiosk(self):
        d = tempfile.mkdtemp(dir=os.environ.get("TMPDIR") or None)
        self.addCleanup(shutil.rmtree, d, True)
        web = os.path.join(d, "web")
        os.makedirs(web)
        write(os.path.join(web, "index.html"), "old\n")
        start = time.time() + 5           # the kiosk started after the tree was written
        u = {"scope": "system", "unit": "gale-kiosk.service", "files": [web], "job": False}
        self.assertEqual(ds.unit_check(u, lambda *a: ("active", start))[3], [])
        staged = os.path.join(d, "web.deploy-new")  # as deploy writes a tree: staged, then renamed into place
        os.makedirs(staged)
        write(os.path.join(staged, "index.html"), "new\n")
        os.utime(staged, (start + 60, start + 60))
        os.rename(web, os.path.join(d, "web.bak"))
        os.rename(staged, web)
        what, _, _, changed = ds.unit_check(u, lambda *a: ("active", start))
        self.assertEqual((what, [f for f, _ in changed]), ("running", [web]))

    def test_har_gives_its_engine_the_modem_set(self):
        """#38: Har copies the modem set it builds into ~/greybeard-ale/bin, as Gangleri does."""
        for n, home, build in (("har.map", "/home/stationb", "build/rx-modem/bin"),
                               ("gangleri.map", "/home/stationa", "build/m110a-build/bin")):
            m = ds.parse_map(ds.load_map(os.path.join(STATIONS, n), CONFIG), home, n)
            e = {x["run"]: x for x in m["entries"]}
            for prog in ("m110a_rx", "m110d_rx", "modem_tx_wav"):
                with self.subTest(map=n, prog=prog):
                    x = e[f"{home}/greybeard-ale/bin/{prog}"]
                    self.assertEqual((x["kind"], x["src"], x["mode"]), ("build", f"{build}/{prog}", 0o755))
            r = e[f"{home}/greybeard-ale/bin/reencode_check.py"]
            self.assertEqual((r["kind"], r["src"], r["mode"]),
                             ("copy", "third_party/m110-modem/test/rx/reencode_check.py", 0o644))

    def test_receive_units_preserve_live_settings(self):
        """Live base units from 2026-12-13, with the #130 changes and Har’s #184 list refresh."""
        config = CONFIG
        for station in ("gangleri", "har"):
            with self.subTest(station=station):
                name = station + ".map"
                home = "/home/" + config[station + "_user"]
                m = ds.parse_map(ds.load_map(os.path.join(STATIONS, name), config), home, name)
                unit = next(e for e in m["entries"] if e["run"] == "/etc/systemd/system/gale-rx.service")
                rendered = ds.render(read(os.path.join(EXAMPLE, unit["src"])), config)
                fixture = os.path.join(EXAMPLE, f"station_private/fixtures/gale-rx-{station}.service")
                expected = set(read(fixture).splitlines()) - {""}
                if station == "gangleri":
                    expected.remove("CPUQuota=50%")
                else:
                    expected.add(f"ExecStartPre=/usr/bin/python3 -I {home}/greybeard-ale/tools/channels.py draws-install")
                expected.add("Environment=GALE_RX_BACKGROUND_UNITS=yes")
                # systemd expands %% to a literal percent in Environment=.
                actual = {line.replace("%%", "%") for line in rendered.splitlines() if line}
                self.assertEqual(expected, actual)

    def test_receive_unit_is_deployed_and_verified_without_a_shared_quota(self):
        path = "/etc/systemd/system/gale-rx.service"
        for n, group in (("gangleri", "scu17-audio"), ("har", "audio")):
            with self.subTest(station=n):
                home = "/home/" + CONFIG[n + "_user"]
                m = ds.parse_map(ds.load_map(os.path.join(STATIONS, n + ".map"), CONFIG), home, n + ".map")
                entries = {e["run"]: e for e in m["entries"]}
                self.assertEqual(entries[path]["kind"], "copy")
                rx = next(u for u in m["units"] if u["unit"] == "gale-rx.service")
                self.assertIn(path, rx["files"])
                for run, e in entries.items():
                    if run == path or run.startswith(path + ".d/"):
                        rendered = ds.render(read(os.path.join(EXAMPLE, e["src"])), CONFIG)
                        self.assertNotIn("CPUQuota=", rendered)
                        # The mover runs in gale-rx-mover, outside this cgroup (issue #14): no file opts out.
                        self.assertNotIn("GALE_RX_MOVER_UNIT", rendered)
                        if run == path:
                            self.assertIn("SupplementaryGroups=" + group, rendered)
                            self.assertIn(f"ExecStart=/usr/bin/python3 -I {home}/greybeard-ale/tools/gale_rx.py run", rendered)
                            self.assertIn("Environment=GALE_RX_BACKGROUND_UNITS=yes", rendered)
                            if n == "gangleri":
                                self.assertIn("GALE_RX_DECODE_CPU_QUOTA=150%%", rendered)

    def test_station_maps_build_and_wire_payload_transmitters(self):
        dropin = "/etc/systemd/system/gale-rx.service.d/60-greybeard-payload-tx.conf"
        for n, home, bin_dir, modem_build in (
                ("gangleri", "/home/stationa", "fixture/first/bin", "build/m110a-build"),
                ("har", "/home/stationb", "fixture/second/bin", "build/rx-modem")):
            with self.subTest(station=n):
                settings = {**CONFIG, n + "_bin": bin_dir}
                m = ds.parse_map(ds.load_map(os.path.join(STATIONS, f"{n}.map"), settings), home, f"{n}.map")
                entries = {e["run"]: e for e in m["entries"]}
                makes = {mk["args"][1]: mk["args"][2:] for mk in m["makes"]
                         if mk["repo"] == "greybeard-ale" and mk["recipe"] == "cmake"}
                config = entries[dropin]
                self.assertEqual((config["kind"], config["repo"], config["mode"]),
                                 ("copy", "greybeard-ale", 0o644))
                env_lines = ds.render(read(os.path.join(EXAMPLE, config["src"])), settings).splitlines()
                for target, build, src, env in (
                        ("m110d_tx", modem_build, f"{modem_build}/bin/m110d_tx", "GALE_M110D_TX"),
                        ("appc_tx", "build", "build/appc_tx", "GALE_APPC_TX")):
                    run = f"{home}/{bin_dir}/{target}"
                    self.assertIn(target, makes[build])
                    e = entries[run]
                    self.assertEqual((e["kind"], e["repo"], e["src"], e["mode"]),
                                     ("build", "greybeard-ale", src, 0o755))
                    self.assertIn(f"Environment={env}={run}", env_lines)
                unit = next(u for u in m["units"] if u["unit"] == "gale-rx.service")
                self.assertIn(dropin, unit["files"])

    def test_each_station_names_its_long_running_units(self):
        """#35: the units verify checks for a file changed after they started."""
        want = {
            "gangleri.map": {"gale-key.service", "gale-key-approver.service", "gale-rx.service",
                             "gale-live-110a-ft897d.service", "gale-live-110d-ft897d.service", "gale-rtp-send-ft897d.service",
                             "gale-appa-tx-ft897d.service", "appliance-core.service", "gale-kiosk.service", "gale-kiosk-state.service",
                             "ale-engine.service", "ale-scan.service", "ale-lqa.service", "gps-pps.service",
                             "gale-roundtrip.service", "gale-roundtrip-preflight.service",
                             "gale-roundtrip-start.path", "chrony.service"},
            "har.map": {"gale-rx.service", "gale-live-110a.service", "gale-live-110d.service", "gale-appa-tx.service", "draws-rtprecv.service",
                        "appliance-core.service", "gale-kiosk.service", "gale-kiosk-state.service",
                        "ale-engine.service", "ale-scan.service", "ale-lqa.service", "pi:draws-rtpsend.service",
                        "pi:rigctld-draws.service", "pi:draws-ptt-safe.service", "pi:draws-txplay.service",
                        "chrony.service", "pi:chrony.service", "ale-catchup.service", "ale-catchup.timer"},
        }
        for n, units in want.items():
            m = ds.parse_map(ds.load_map(os.path.join(STATIONS, n), CONFIG), "/home/u", n)
            self.assertEqual({u["unit"] for u in m["units"]}, units, n)
            rx = next(u for u in m["units"] if u["unit"] == "gale-rx.service")
            for mod in ("gale_rx", "services", "sis", "radio_mode"):
                with self.subTest(map=n, module=mod):
                    self.assertIn(f"/home/u/greybeard-ale/tools/{mod}.py", rx["files"])

    def test_each_station_deploys_and_starts_its_5066_radio_path(self):
        """Step 3 of the ARQ order: --fresh names the node and the Appendix A transmitter in gale-rx.conf, copies the
        transmitter's unit and enables it, and both units restart on a change to what they run."""
        conf = "/home/u/.local/share/greybeard-ale/private/rx-sched/gale-rx.conf"
        for station, unit in (("har", "gale-appa-tx.service"), ("gangleri", "gale-appa-tx-ft897d.service")):
            n = station + ".map"
            node = f"/home/u/{CONFIG[station + '_bin']}/s5066-node"
            with self.subTest(map=n):
                m = ds.parse_map(ds.load_map(os.path.join(STATIONS, n), CONFIG), "/home/u", n)
                keys = {k["key"]: k["value"] for k in m["keys"] if k["run"] == conf}
                self.assertEqual({k: keys.get(k) for k in ("s5066-node", "s5066-air", "appa-tx-spool")},
                                 {"s5066-node": node, "s5066-air": "radio",
                                  "appa-tx-spool": "/run/greybeard/tx/appa-tx/spool.wav"})
                self.assertIn(unit, [u["unit"] for u in m["enabled"]])
                e = {x["run"]: x for x in m["entries"]}
                self.assertEqual(e[f"/etc/systemd/system/{unit}"]["src"], f"scripts/units/{unit}")
                files = {f for u in m["units"] if u["unit"] == unit for f in u["files"]}
                self.assertIn("/home/u/greybeard-ale/tools/appa_tx.py", files)
                rx = {f for u in m["units"] if u["unit"] == "gale-rx.service" for f in u["files"]}
                self.assertIn("/home/u/greybeard-ale/tools/appa_tx.py", rx)

    def test_each_station_writes_its_outgoing_audio_in_ram(self):
        """Issue #98 (Alex, 2026-12-02: "Outgoing audio only"): the Appendix A transmitter's spool, the key line that
        names it in gale-rx.conf and (on Har) the radio head's bursts are in the RAM outbox /run/greybeard/tx; every
        unit that writes there needs its mount (RequiresMountsFor), the drop-ins are mapped and on the unit lines so
        verify names a unit started before them."""
        conf = "/home/u/.local/share/greybeard-ale/private/rx-sched/gale-rx.conf"
        for n, appa, dropins in (("har.map", "gale-appa-tx.service", ("gale-rx.service",)),
                                 ("gangleri.map", "gale-appa-tx-ft897d.service", ("gale-rx.service", "gale-key.service"))):
            with self.subTest(map=n):
                m = ds.parse_map(ds.load_map(os.path.join(STATIONS, n), CONFIG), "/home/u", n)
                keys = {k["key"]: k["value"] for k in m["keys"] if k["run"] == conf}
                unit = read(os.path.join(EXAMPLE, "scripts", "units", appa))
                self.assertIn(f"--spool {keys['appa-tx-spool']}\n", unit)
                self.assertTrue(keys["appa-tx-spool"].startswith("/run/greybeard/tx/"))
                self.assertIn("RequiresMountsFor=/run/greybeard/tx\n", unit)
                if n == "har.map":
                    self.assertEqual(keys["unit-spool"], "/run/greybeard/tx/unit-tx")
                e = {x["run"]: x for x in m["entries"]}
                for u in dropins:
                    d = f"/etc/systemd/system/{u}.d/greybeard-tx.conf"
                    self.assertEqual((e[d]["kind"], e[d]["src"]), ("copy", "deploy/units/greybeard-tx.conf"))
                    self.assertIn(d, {f for x in m["units"] if x["unit"] == u for f in x["files"]})
        self.assertIn("RequiresMountsFor=/run/greybeard/tx\n", read(os.path.join(EXAMPLE, "deploy", "units", "greybeard-tx.conf")))

    def test_each_station_maps_the_engineering_drop_in_beside_each_unit(self):
        """design-v2 A: every unit eng_takeover.DROPINS names gets deploy/units/50-greybeard-eng.conf (root 0644 in
        /etc/systemd/system, the station user's in ~/.config/systemd/user), and every unit the take-over stops is one."""
        sys.path.insert(0, os.path.join(REPO, "tools"))
        import eng_takeover as et
        self.assertIn("ConditionPathExists=!/run/greybeard-eng/active\n",
                      read(os.path.join(EXAMPLE, "deploy", "units", et.DROPIN)))
        for st in ("gangleri", "har"):
            with self.subTest(station=st):
                m = ds.parse_map(ds.load_map(os.path.join(STATIONS, f"{st}.map"), CONFIG), "/home/u", f"{st}.map")
                got = {e["run"]: e for e in m["entries"] if e["run"].endswith("/" + et.DROPIN)}
                want = {f"/etc/systemd/system/{u}.d/{et.DROPIN}" for u in et.DROPINS[st]["system"]} | \
                       {f"/home/u/.config/systemd/user/{u}.d/{et.DROPIN}" for u in et.DROPINS[st]["user"]}
                self.assertEqual(set(got), want)
                for run, e in got.items():
                    self.assertEqual((e["kind"], e["src"], e["mode"]), ("copy", f"deploy/units/{et.DROPIN}", 0o644))
                    self.assertEqual(e["owner"] == "root", run.startswith("/etc/"))
                for scope, unit in et.PLAN[st]:
                    if unit != "ale-world.path":  # retired: the deploy disables it
                        self.assertIn(unit, et.DROPINS[st][scope], f"{scope} {unit} is stopped but has no drop-in")

    def test_each_station_gives_the_scanner_a_lag_file_and_gale_rx_the_same_one(self):
        """#10: a fresh deploy sets the scanner's GALE_SCAN_LAG_FILE (a drop-in beside ale-scan, in the station user's
        runtime dir) and gale-rx.conf's defer-lag-s and scanner-lag-file, naming the same path."""
        drop = read(os.path.join(EXAMPLE, "deploy", "units", "60-greybeard-scan-lag.conf"))
        self.assertIn('Environment="GALE_SCAN_LAG_FILE=%t/ale-scan.lag.json"\n', drop)
        self.assertLess(drop.index("[Service]"), drop.index("Environment="))
        for st in ("gangleri", "har"):
            with self.subTest(station=st):
                m = ds.parse_map(ds.load_map(os.path.join(STATIONS, f"{st}.map"), CONFIG), "/home/u", f"{st}.map")
                d = "/home/u/.config/systemd/user/ale-scan.service.d/60-greybeard-scan-lag.conf"
                e = {x["run"]: x for x in m["entries"]}[d]
                self.assertEqual((e["kind"], e["src"], e["mode"]), ("copy", "deploy/units/60-greybeard-scan-lag.conf", 0o644))
                self.assertIn(d, {f for x in m["units"] if x["unit"] == "ale-scan.service" for f in x["files"]})
                keys = {k["key"]: k["value"] for k in m["keys"] if k["run"].endswith("/rx-sched/gale-rx.conf")}
                self.assertEqual(keys["scanner-lag-file"], "%t/ale-scan.lag.json")  # --fresh: the user's runtime dir
                self.assertEqual(fs.runtime_value(keys["scanner-lag-file"]),
                                 os.path.join(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}", "ale-scan.lag.json"))
                self.assertGreater(float(keys["defer-lag-s"]), 0)

    def test_each_live_decoder_finds_the_check_s_tools_and_restarts_with_its_check(self):
        """#15, #175: live-110a checks each burst it delivers with tools/content_check.py, which runs
        reencode_check.py, modem_tx_wav and m110a_rx from --check-bin-dir, else beside --modem. Each station's
        map installs all three in that directory, and the unit restarts when content_check.py changes (live-110a
        imports it once). Gangleri's m110_lan runs from build/m110-lan/bin, which holds none of them."""
        config = dict(CONFIG, gangleri_bin=".local/lib/greybeard-ale/rx-sched/bin",
                      har_bin="greybeard-ale/build/rx-bin")
        seen = 0
        for n in self.maps():
            text = ds.load_map(os.path.join(STATIONS, n), config)
            m0 = ds.parse_map(text, "/home/u", n)
            for e in m0["entries"]:
                if not (e["kind"] == "copy" and e["src"].startswith("scripts/units/")
                        and "live_110a.py run" in read(os.path.join(EXAMPLE, e["src"]))):
                    continue
                unit = read(os.path.join(EXAMPLE, e["src"]))
                home = re.search(r"^Environment=HOME=(\S+)$", unit, re.M).group(1)
                m = ds.parse_map(text, home, n)  # the unit names absolute paths under the station user's home
                exec_ = re.search(r"^ExecStart=((?:.*\\\n)*.*)$", unit, re.M).group(1).replace("\\\n", " ")
                arg = lambda k: (re.search(rf"--{k} (\S+)", exec_) or [None, None])[1]
                bin_dir = arg("check-bin-dir") or os.path.dirname(arg("modem"))
                running = {x["run"] for x in m["entries"]}
                name = os.path.basename(e["run"])
                with self.subTest(map=n, unit=name):
                    seen += 1
                    for tool in ("reencode_check.py", "modem_tx_wav", "m110a_rx"):
                        self.assertTrue(os.path.join(bin_dir, tool) in running, f"{tool} is not installed in {bin_dir}")
                    self.assertIn(arg("modem"), running)
                    env = dict(re.findall(r"^Environment=(\w+)=(\S+)$", unit, re.M))
                    appc = arg("appc-rx") or env.get("GALE_APPC_RX", f"{home}/{config['gangleri_bin']}/appc_rx")
                    self.assertIn(appc, running)
                    decoder = next(x for x in m["entries"] if x["run"] == appc)
                    self.assertEqual((decoder["kind"], decoder["src"], decoder["mode"]),
                                     ("build", "build/appc_rx", 0o755))
                    [u] = [u for u in m["units"] if u["unit"] == name]
                    for mod in ("live_110a.py", "content_check.py"):
                        self.assertIn(f"{home}/greybeard-ale/tools/{mod}", u["files"], f"{name} does not restart on {mod}")
        self.assertEqual(seen, 2, "one live decoder unit per station")

    def test_every_local_import_is_mapped(self):
        """Each mapped tools/*.py's own imports and the sibling tools it runs are mapped too."""
        tools = os.path.join(REPO, "tools")
        local = {f[:-3] for f in os.listdir(tools) if f.endswith(".py")}

        def needs(mod):
            src = read(os.path.join(tools, mod + ".py"))
            out = set()
            for node in ast.walk(ast.parse(src)):
                if isinstance(node, ast.Import):
                    out |= {a.name.split(".")[0] for a in node.names}
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    out.add(node.module.split(".")[0])
            out |= set(re.findall(r'os\.path\.join\(HERE, "([a-z_0-9]+)\.py"\)', src))
            return out & local

        for n in self.maps():
            m = ds.parse_map(ds.load_map(os.path.join(STATIONS, n), CONFIG), "/home/u", n)
            by_dir = {}
            for e in m["entries"]:
                if e["repo"] == "greybeard-ale" and e["src"].endswith(".py") and \
                        e["src"].startswith("tools/") and e["kind"] in ("run", "copy"):
                    by_dir.setdefault((e["kind"] == "copy", os.path.dirname(e["run"])), set()).add(
                        os.path.basename(e["src"])[:-3])
            for (_, d), mods in by_dir.items():
                for mod in sorted(mods):
                    for dep in sorted(needs(mod)):
                        with self.subTest(map=n, dir=d, module=mod, needs=dep):
                            self.assertIn(dep, mods)


# ---- deploy and verify on a fake station ----------------------------------------------------

class FakeStation(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="deploy-station-")
        self.addCleanup(shutil.rmtree, self.tmp)
        isolate_station_files(self, self.tmp)
        self.home = os.path.join(self.tmp, "home")
        self.sys = os.path.join(self.tmp, "sys")
        # Mock stations must never scan the host process table or invoke sudo.
        empty = tempfile.mkdtemp(dir=self.tmp)
        self.addCleanup(setattr, ds, "PROC", ds.PROC)
        ds.PROC = empty
        co = self.co = os.path.join(self.home, "co")
        os.makedirs(co)
        sh("git", "init", "-q", "-b", "main", cwd=co)
        sh("git", "config", "user.email", "t@example.invalid", cwd=co)
        sh("git", "config", "user.name", "t", cwd=co)
        write(f"{co}/tools/key.py", "print('key')\n", 0o755)
        write(f"{co}/tools/rx.py", "print('rx')\n")
        write(f"{co}/plans/table.json", '{"v": 1}\n')
        write(f"{co}/.gitignore", "build/\ndist/\n")
        sh("git", "add", "-A", cwd=co)
        sh("git", "commit", "-q", "-m", "one", cwd=co)
        write(f"{co}/build/core", "core-build-1\n", 0o755)   # an untracked build output
        write(f"{co}/build/m110", "modem-build-1\n", 0o755)
        write(f"{co}/dist/index.html", "<html>1</html>\n")
        write(f"{co}/dist/assets/app.js", "app1\n")
        write(f"{self.sys}/etc/station.conf", "local=1\n")
        own = f"{ME}:{MYGROUP}"
        self.map_text = (
            "station fake\n"
            "repo co ~/co\n"
            f"copy {self.sys}/lib/key.py co:tools/key.py {own} 0755\n"
            f"copy {self.sys}/etc/table.json co:plans/table.json {own} 0644\n"
            "run co:tools/rx.py\n"
            "build = co:build/core\n"
            f"build {self.sys}/lib/bin/m110 co:build/m110 {own} 0755\n"
            f"tree {self.sys}/web co:dist {own} 0664\n"
            f"local {self.sys}/etc/station.conf\n")
        self.map_path = os.path.join(self.tmp, "fake.map")
        write(self.map_path, self.map_text)
        self.manifest = os.path.join(self.tmp, "var", "deploy-manifest.json")
        os.makedirs(os.path.dirname(self.manifest))
        orig_repo = ds.DEPLOYED_COMMIT_REPO
        ds.DEPLOYED_COMMIT_REPO = "co"  # the fake checkout plays greybeard-ale for DEPLOYED_COMMIT
        self.addCleanup(setattr, ds, "DEPLOYED_COMMIT_REPO", orig_repo)

    def run_main(self, action, *extra):
        out = io.StringIO()
        old = sys.stdout
        sys.stdout = out
        try:
            rc = ds.main([action, "--map", self.map_path, "--manifest", self.manifest,
                          "--home", self.home, "--no-host-check", *extra])
        finally:
            sys.stdout = old
        return rc, out.getvalue()

    def diffs(self):
        rc, out = self.run_main("verify")
        return rc, [ln for ln in out.splitlines() if ln.startswith("DIFF ")], out

    def deployed(self):
        rc, out = self.run_main("deploy")
        self.assertEqual(rc, 0, out)
        return out

    # -- the private data folders end owner-only (issue #134)

    def private_tree(self, mode):
        priv = os.path.join(self.home, ".local/share/greybeard-ale/private")
        sub = os.path.join(priv, "rx-sched")
        os.makedirs(sub)
        inner = os.path.join(sub, "gale-rx.conf")
        write(inner, "x=1\n", 0o664)
        for d in (priv, sub):
            os.chmod(d, mode)
        return priv, sub, inner

    def test_deploy_tightens_an_existing_private_folder_to_0700(self):
        priv, sub, inner = self.private_tree(0o775)
        before = os.stat(inner)
        out = self.deployed()
        self.assertEqual(stat.S_IMODE(os.stat(priv).st_mode), 0o700, out)
        self.assertEqual(stat.S_IMODE(os.stat(sub).st_mode), 0o700, out)
        self.assertIn(f"TIGHTENED {priv} from 0775 to 0700", out)
        after = os.stat(inner)  # what is inside is never touched
        self.assertEqual((after.st_mode, after.st_mtime_ns, after.st_ino), (before.st_mode, before.st_mtime_ns, before.st_ino))
        self.assertEqual(read(inner), "x=1\n")

    def test_dry_run_names_the_tightening_and_changes_nothing(self):
        priv, sub, _ = self.private_tree(0o775)
        rc, out = self.run_main("deploy", "--dry-run")
        self.assertEqual(rc, 0, out)
        self.assertIn(f"WOULD TIGHTEN {priv} from 0775 to 0700", out)
        self.assertEqual(stat.S_IMODE(os.stat(priv).st_mode), 0o775)

    def test_a_missing_or_owner_only_private_folder_is_left_alone(self):
        out = self.deployed()  # none there: none made
        self.assertFalse(os.path.lexists(os.path.join(self.home, ".local/share/greybeard-ale")), out)
        priv, _, _ = self.private_tree(0o700)
        self.assertNotIn("TIGHTEN", self.deployed())
        self.assertEqual(stat.S_IMODE(os.stat(priv).st_mode), 0o700)

    # -- verify before any deploy

    def test_no_manifest_never_passes(self):
        self.deployed()
        os.remove(self.manifest)
        rc, d, out = self.diffs()
        self.assertEqual(rc, 1)
        self.assertEqual(len(d), 1, out)
        self.assertIn("no manifest", d[0])

    def test_before_deploy_names_each_missing_copy(self):
        rc, d, out = self.diffs()
        self.assertEqual(rc, 1)
        text = "\n".join(d)
        self.assertIn(f"{self.sys}/lib/key.py: missing", text)
        self.assertIn(f"{self.sys}/web/index.html: missing", text)
        self.assertIn(f"{self.sys}/lib/bin/m110: missing", text)
        self.assertNotIn(f"{self.co}/tools/rx.py", text)  # in place and equal to HEAD

    # -- deploy

    def test_static_copy_inside_web_tree_survives_a_swap_and_is_verified_once(self):
        for root in (f"{self.sys}/web", f"{self.co}/dist"):
            path = f"{root}/references/guide.pdf"
            mapping = self.map_text
            if root == f"{self.co}/dist":
                mapping = mapping.replace(f"tree {self.sys}/web co:dist {ME}:{MYGROUP} 0664", "tree = co:dist")
            write(self.map_path, mapping +
                  f"copy {path} co:plans/table.json {ME}:{MYGROUP} 0644\n")
            self.deployed()
            self.assertEqual(self.diffs()[1], [])
            write(f"{self.co}/dist/index.html", root)
            self.deployed()
            self.assertEqual(self.diffs()[1], [])
            write(path, "changed")
            files = json.loads(read(self.manifest))["files"]
            self.assertEqual([f["kind"] for f in files if f["running_path"] == path], ["copy"])
            self.assertTrue(any(path in d for d in self.diffs()[1]))

    def test_draws_deploy_and_controller_restart_install_follow_on_roles(self):
        import channels

        m = ds.parse_map(self.map_text, self.home)
        m["present"].append({"run": "pi:/etc/draws-station/channels"})
        checkouts = ds.open_checkouts(m)
        loader = os.path.join(self.home, ".local/bin/draws-chanload")
        write(loader, '#!/bin/sh\ntest "$1" = - && cat > "$HOME/installed"\n', 0o755)
        installed = os.path.join(self.home, "installed")

        def setup_tables():
            for kind in ("channels", "services"):
                path = os.path.join(self.sys, kind, "amateur.json")
                write(path, read(os.path.join(REPO, "plans", kind, "amateur.json")))
                os.chmod(os.path.dirname(path), 0o755)

        def install(cmd):
            self.assertEqual(cmd[1:3], ["-I", os.path.join(self.co, "tools/channels.py")])
            self.assertEqual(channels.main(cmd[3:], owner_uid=os.getuid()), 0)

        def check_roles():
            self.assertTrue(os.path.exists(installed), "unit list was never installed")
            labels = {line.split()[1] for line in read(installed).splitlines() if not line.startswith("#")}
            rows = channels.load_all(channels.DEFAULT_DIR, owner_uid=os.getuid())["amateur"]
            service = channels.services.load_all(channels.services.DEFAULT_DIR, owner_uid=os.getuid())["amateur"]
            calling = service["receive"]["park_channel"]
            self.assertTrue(calling in labels, "calling")
            for role in ("voice", "data"):
                targets = channels.follow_on(rows, service, calling, role, automatic=False)
                self.assertTrue(targets and all(r["label"] in labels for r in targets), role)

        with mock.patch.dict(os.environ, HOME=self.home), \
                mock.patch.object(channels, "DEFAULT_DIR", os.path.join(self.sys, "channels")), \
                mock.patch.object(channels.services, "DEFAULT_DIR", os.path.join(self.sys, "services")):
            real_run = ds.run_cmd

            def run(cmd, *args, **kwargs):
                if cmd[-1] == "draws-install":
                    return install(cmd)
                return real_run(cmd, *args, **kwargs)

            with mock.patch.object(ds, "run_cmd", run):
                for dry in (True, False):
                    self.assertEqual(ds.deploy(m, self.map_text, "fake", self.manifest, checkouts,
                                               dry, io.StringIO(), after_copy=setup_tables), 0)
                    if dry:
                        self.assertFalse(os.path.exists(installed))
            check_roles()
            original = read(installed)
            os.unlink(installed)

            # T2 and --fresh use the same systemd restart. Execute Har's actual pre-start command.
            unit = read(os.path.join(EXAMPLE, "deploy/units/gale-rx-har.service"))
            def restart(scope, action, name):
                if action == "reset-failed":
                    self.assertEqual((scope, name), ("system", "gale-rx.service"))
                    return
                self.assertEqual((scope, action, name), ("system", "restart", "gale-rx.service"))
                for line in unit.splitlines():
                    if line.startswith("ExecStartPre="):
                        install(shlex.split(line.split("=", 1)[1].replace("/home/{{har_user}}/greybeard-ale", self.co)))

            sx = mock.Mock()
            sx.systemctl.side_effect = restart
            sx.show.return_value = {"ActiveState": "active"}
            sx.api.return_value = {"keying": {"controller": "answering"}}
            fs.restart_controller(sx, 0, lambda line: None)
            check_roles()
            self.assertTrue(read(installed) == original)

            # A refused table must never result in a partial replacement.
            write(os.path.join(self.sys, "channels", "bad.json"), "{}")
            with mock.patch.object(sys, "stderr", io.StringIO()):
                self.assertNotEqual(channels.draws_install(os.getuid()), 0)
            self.assertTrue(read(installed) == original)

    def test_deploy_then_verify_is_clean(self):
        out = self.deployed()
        self.assertIn("nothing was restarted", out)
        rc, d, out = self.diffs()
        self.assertEqual((rc, d), (0, []), out)
        self.assertIn("verify fake: ok", out)
        self.assertEqual(read(f"{self.sys}/lib/key.py"), "print('key')\n")
        self.assertEqual(stat.S_IMODE(os.stat(f"{self.sys}/lib/key.py").st_mode), 0o755)
        self.assertEqual(stat.S_IMODE(os.stat(f"{self.sys}/web/index.html").st_mode), 0o664)
        self.assertEqual(read(f"{self.sys}/web/assets/app.js"), "app1\n")

    def test_manifest_format(self):
        self.deployed()
        man = json.loads(read(self.manifest))
        head = subprocess.run(["git", "-C", self.co, "rev-parse", "HEAD"], capture_output=True,
                              text=True).stdout.strip()
        self.assertEqual(man["format"], 1)
        self.assertEqual(man["station"], "fake")
        self.assertEqual(man["checkouts"], {"co": {"path": self.co, "commit": head}})
        self.assertRegex(man["deployed_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertEqual(man["map_sha256"], ds.sha256_bytes(self.map_text.encode()))
        files = {f["running_path"]: f for f in man["files"]}
        self.assertEqual(set(files), {
            f"{self.sys}/lib/key.py", f"{self.sys}/etc/table.json", f"{self.co}/tools/rx.py",
            f"{self.co}/build/core", f"{self.sys}/lib/bin/m110", f"{self.sys}/web/index.html",
            f"{self.sys}/web/assets/app.js", f"{self.sys}/etc/station.conf"})
        k = files[f"{self.sys}/lib/key.py"]
        self.assertEqual(k["kind"], "copy")
        self.assertEqual(k["source_path"], f"{self.co}/tools/key.py")
        self.assertEqual(k["sha256"], ds.sha256_bytes(b"print('key')\n"))
        self.assertEqual((k["owner"], k["group"], k["mode"]), (ME, MYGROUP, "0755"))
        self.assertIsNone(files[f"{self.sys}/etc/station.conf"]["source_path"])

    def test_manifest_id(self):
        self.deployed()
        man = json.loads(read(self.manifest))
        rows = sorted((f["running_path"], f["sha256"]) for f in man["files"])
        want = ds.sha256_bytes("".join(f"{h}  {p}\n" for p, h in rows).encode())
        self.assertEqual(man["manifest_id"], want)
        rc, out = self.run_main("verify")
        self.assertIn(f"manifest_id {want}", out)
        # the same files at the same hashes: the same id on a second deploy
        self.deployed()
        self.assertEqual(json.loads(read(self.manifest))["manifest_id"], want)
        # a new hash: a new id
        write(f"{self.co}/tools/key.py", "print('key 2')\n", 0o755)
        sh("git", "add", "tools/key.py", cwd=self.co)
        sh("git", "commit", "-q", "-m", "two", cwd=self.co)
        self.deployed()
        self.assertNotEqual(json.loads(read(self.manifest))["manifest_id"], want)

    def test_a_tampered_manifest_id_is_named(self):
        self.deployed()
        man = json.loads(read(self.manifest))
        man["manifest_id"] = "0" * 64
        write(self.manifest, json.dumps(man))
        self.assertDiff(self.manifest, "manifest_id does not match")

    def test_deploy_copies_head_not_the_working_tree(self):
        write(f"{self.co}/tools/key.py", "print('uncommitted')\n", 0o755)
        self.deployed()
        self.assertEqual(read(f"{self.sys}/lib/key.py"), "print('key')\n")

    def test_deploy_keeps_a_bak_of_what_it_replaces(self):
        write(f"{self.sys}/lib/key.py", "old\n", 0o755)
        self.deployed()
        baks = [f for f in os.listdir(f"{self.sys}/lib") if f.startswith("key.py.bak-deploy-")]
        self.assertEqual(len(baks), 1)
        self.assertEqual(read(f"{self.sys}/lib/{baks[0]}"), "old\n")
        write(f"{self.sys}/web/stale.js", "x\n")
        write(f"{self.co}/dist/index.html", "<html>2</html>\n")
        self.deployed()
        self.assertFalse(os.path.exists(f"{self.sys}/web/stale.js"))
        old = [f for f in os.listdir(self.sys) if f.startswith("web.bak-deploy-")]
        self.assertEqual(len(old), 1)
        self.assertTrue(os.path.exists(f"{self.sys}/{old[0]}/stale.js"))

    def test_deploy_refuses_while_the_engineering_take_over_is_active(self):
        """design-v2 A: no deploy (a dry run included, --fresh's first check) while /run/greybeard-eng/active exists."""
        marker = os.path.join(self.tmp_eng(), "active")
        write(marker, "session=x\nstarted=2026-12-04T00:00:00Z\n")
        orig = ds.ENG_MARKER
        ds.ENG_MARKER = marker
        self.addCleanup(setattr, ds, "ENG_MARKER", orig)
        rc, out = self.run_main("deploy")
        self.assertEqual(rc, 2, out)
        self.assertFalse(os.path.exists(f"{self.sys}/lib/key.py"), "nothing was copied")
        m = ds.parse_map(read(self.map_path), self.home, "fake.map")
        buf = io.StringIO()
        self.assertEqual(ds.deploy(m, read(self.map_path), "fake.map", self.manifest, ds.open_checkouts(m), True, buf), 1)
        self.assertIn("REFUSED the engineering take-over is active", buf.getvalue())
        os.unlink(marker)
        self.deployed()

    def tmp_eng(self):
        d = tempfile.mkdtemp(prefix="eng.", dir=os.environ.get("TMPDIR") or None)
        self.addCleanup(shutil.rmtree, d, True)
        return d

    def test_deploy_refuses_a_dirty_in_place_file_and_changes_nothing(self):
        write(f"{self.co}/tools/rx.py", "print('edited')\n")
        rc, out = self.run_main("deploy")
        self.assertEqual(rc, 1)
        self.assertIn(f"REFUSED {self.co}/tools/rx.py", out)
        self.assertFalse(os.path.exists(f"{self.sys}/lib/key.py"))
        self.assertFalse(os.path.exists(self.manifest))

    def test_deploy_refuses_a_missing_build(self):
        os.remove(f"{self.co}/build/m110")
        rc, out = self.run_main("deploy")
        self.assertEqual(rc, 1)
        self.assertIn("no build output", out)
        self.assertFalse(os.path.exists(self.manifest))

    def test_dry_run_changes_nothing(self):
        rc, out = self.run_main("deploy", "--dry-run")
        self.assertEqual(rc, 0, out)
        self.assertIn(f"WOULD COPY {self.sys}/lib/key.py", out)
        self.assertIn(f"WOULD COPY {self.sys}/web/", out)
        self.assertFalse(os.path.exists(f"{self.sys}/lib/key.py"))
        self.assertFalse(os.path.exists(self.manifest))

    # -- verify after a deploy: each kind of drift is named

    # -- build steps

    def with_make(self, script):
        """Add a make line whose command is a shell script run in the checkout (the real recipes'
        argv are tested in Parse.test_recipes_run_at_nice_19)."""
        write(self.map_path, self.map_text.replace("repo co ~/co\n", "repo co ~/co\nmake co npm .\n"))
        orig = ds.make_cmds
        ds.make_cmds = lambda mk, cos: [(["sh", "-c", script], cos[mk["repo"]].path)]
        self.addCleanup(setattr, ds, "make_cmds", orig)

    def with_part(self):
        """A `when co:part` make and build line, as the stations' MELPe lines (third_party/melpe, side-loaded)."""
        own = f"{ME}:{MYGROUP}"
        write(self.map_path, self.map_text.replace("repo co ~/co\n", "repo co ~/co\nwhen co:part make co cmake part build/part t\n")
              + f"when co:part build {self.sys}/lib/bin/part.so co:build/part/part.so {own} 0755\n")
        orig = ds.make_cmds
        ds.make_cmds = lambda mk, cos: [(["sh", "-c", "mkdir -p build/part && echo part > build/part/part.so"],
                                         cos[mk["repo"]].path)]
        self.addCleanup(setattr, ds, "make_cmds", orig)

    def test_a_when_line_without_its_dir_is_skipped(self):
        self.with_part()
        rc, out = self.run_main("deploy", "--dry-run")
        self.assertEqual(rc, 0, out)
        self.assertIn("SKIPPED make co cmake part build/part t: co:part is not in the checkout", out)
        self.assertIn(f"SKIPPED build {self.sys}/lib/bin/part.so: co:part is not in the checkout", out)
        self.assertNotIn("WOULD BUILD", out)
        self.assertNotIn("REFUSED", out)
        self.assertIn("dry run, 0 to build", out)
        self.deployed()
        self.assertFalse(os.path.exists(f"{self.sys}/lib/bin/part.so"))
        rc, d, out = self.diffs()
        self.assertEqual((rc, d), (0, []), out)

    def test_a_when_line_applies_with_its_dir_side_loaded_or_tracked(self):
        self.with_part()
        write(f"{self.co}/part/CMakeLists.txt", "# side-loaded\n")  # untracked
        for how in ("side-loaded", "tracked"):
            with self.subTest(how=how):
                if how == "tracked":
                    sh("git", "add", "part", cwd=self.co)
                    sh("git", "commit", "-q", "-m", "part", cwd=self.co)
                rc, out = self.run_main("deploy", "--dry-run")
                self.assertEqual(rc, 0, out)
                self.assertNotIn("SKIPPED", out)
                self.assertIn("WOULD BUILD co cmake part build/part t", out)
                out = self.deployed()
                self.assertIn("BUILT co cmake part build/part t", out)
                self.assertEqual(read(f"{self.sys}/lib/bin/part.so"), "part\n")
                rc, d, out = self.diffs()
                self.assertEqual((rc, d), (0, []), out)

    def test_holds_dir_reads_the_commit_a_checkout_moves_to(self):
        # --fresh checks a deploy against the commit it moves the checkout to (Checkout rev=): a dir tracked
        # at base and not at that commit is gone after the move; an untracked side-loaded copy stays
        base = subprocess.run(["git", "-C", self.co, "rev-parse", "HEAD"], capture_output=True,
                              text=True, check=True).stdout.strip()
        write(f"{self.co}/part/CMakeLists.txt", "# part\n")
        sh("git", "add", "part", cwd=self.co)
        sh("git", "commit", "-q", "-m", "part", cwd=self.co)
        with_part = subprocess.run(["git", "-C", self.co, "rev-parse", "HEAD"], capture_output=True,
                                   text=True, check=True).stdout.strip()
        sh("git", "rm", "-q", "-r", "part", cwd=self.co)
        sh("git", "commit", "-q", "-m", "no part", cwd=self.co)
        without = subprocess.run(["git", "-C", self.co, "rev-parse", "HEAD"], capture_output=True,
                                 text=True, check=True).stdout.strip()
        sh("git", "checkout", "-q", with_part, cwd=self.co)
        self.assertTrue(ds.Checkout(self.co).holds_dir("part"))
        self.assertFalse(ds.Checkout(self.co, rev=without).holds_dir("part"))  # tracked here, removed by the move
        sh("git", "checkout", "-q", base, cwd=self.co)
        write(f"{self.co}/part/CMakeLists.txt", "# side-loaded\n")
        self.assertTrue(ds.Checkout(self.co, rev=without).holds_dir("part"))  # untracked: the move leaves it
        self.assertTrue(ds.Checkout(self.co, rev=with_part).holds_dir("part"))

    def test_deploy_builds_before_it_copies(self):
        shutil.rmtree(f"{self.co}/dist")
        os.remove(f"{self.co}/build/m110")
        self.with_make("mkdir -p dist/assets build && echo '<html>b</html>' > dist/index.html && "
                       "echo appb > dist/assets/app.js && echo modem-b > build/m110")
        out = self.deployed()
        self.assertIn("BUILT co npm .", out)
        self.assertEqual(read(f"{self.sys}/web/index.html"), "<html>b</html>\n")
        self.assertEqual(read(f"{self.sys}/lib/bin/m110"), "modem-b\n")

    def test_fresh_stages_build_tree_and_npm_until_checks_pass(self):
        self.with_make("mkdir -p dist build node_modules && echo web > dist/index.html && "
                       "echo core > build/core && echo modem > build/m110 && echo dep > node_modules/dep")
        text = read(self.map_path)
        m = ds.parse_map(text, self.home)
        checkouts = ds.open_checkouts(m)
        out = io.StringIO()

        def before_copy():
            self.assertEqual(read(f"{self.co}/build/core"), "core-build-1\n")
            self.assertFalse(os.path.exists(f"{self.co}/node_modules/dep"))

        with ds.fresh_builds(m, checkouts, False) as builds:
            rc = ds.deploy(m, text, self.map_path, self.manifest, checkouts, False, out,
                           builds=builds, before_copy=before_copy)
        self.assertEqual(rc, 0, out.getvalue())
        self.assertEqual(read(f"{self.co}/node_modules/dep"), "dep\n")
        self.assertEqual(read(f"{self.co}/build/core"), "core\n")
        self.assertEqual(read(f"{self.sys}/web/index.html"), "web\n")
        rc, diffs, out = self.diffs()
        self.assertEqual((rc, diffs), (0, []), out)

    def test_service_table_check_runs_after_build_and_before_copy(self):
        tables = f"{self.sys}/services"
        table = f"{tables}/amateur.json"
        write(table, "accepted\n")
        script = ('#!/bin/sh\n'
                  'test "$1" = --check-services || exit 3\n'
                  'test "$(cat "$2/amateur.json")" = accepted || exit 7\n')
        self.with_make(f"printf %s {shlex.quote(script)} > build/core && chmod 755 build/core")
        with open(self.map_path, "a") as map_file:
            map_file.write(f"check-services co:build/core {tables}\n"
                           f"copy {table} co:plans/table.json {ME}:{MYGROUP} 0644\n")
        rc, out = self.run_main("deploy", "--dry-run")
        self.assertEqual(rc, 0, out)
        self.assertIn("WOULD CHECK service tables", out)
        rc, out = self.run_main("deploy")
        self.assertEqual(rc, 1, out)
        self.assertIn("service table check failed (exit 7)", out)
        self.assertLess(out.index("BUILT co npm ."), out.index("service table check failed"))
        self.assertFalse(os.path.exists(f"{self.sys}/lib/key.py"))
        self.assertFalse(os.path.exists(self.manifest))
        self.assertEqual(read(table), "accepted\n")

        write(f"{self.co}/plans/table.json", "accepted\n")
        sh("git", "add", "plans/table.json", cwd=self.co)
        sh("git", "commit", "-q", "-m", "accepted table", cwd=self.co)
        os.remove(table)
        rc, out = self.run_main("deploy")
        self.assertEqual(rc, 0, out)
        self.assertLess(out.index("CHECKED service tables"), out.index(f"COPIED {table}"))
        self.assertEqual(read(table), "accepted\n")
        self.assertTrue(os.path.isfile(f"{self.sys}/lib/key.py"))

    def test_dry_run_builds_nothing(self):
        shutil.rmtree(f"{self.co}/dist")
        self.with_make("touch BUILT-MARK")
        rc, out = self.run_main("deploy", "--dry-run")
        self.assertEqual(rc, 0, out)
        self.assertIn("WOULD BUILD co npm .", out)
        self.assertIn(f"WOULD COPY {self.sys}/web (after the build", out)
        self.assertFalse(os.path.exists(f"{self.co}/BUILT-MARK"))
        self.assertFalse(os.path.exists(self.manifest))

    def test_a_failed_build_copies_nothing(self):
        self.with_make("echo the compiler said no >&2; exit 3")
        rc, out = self.run_main("deploy")
        self.assertEqual(rc, 1)
        self.assertIn("REFUSED build failed", out)
        self.assertIn("the compiler said no", out)
        self.assertFalse(os.path.exists(f"{self.sys}/lib/key.py"))
        self.assertFalse(os.path.exists(self.manifest))

    def test_an_uncommitted_edit_in_a_build_source_is_refused(self):
        self.with_make("touch BUILT-MARK")
        write(f"{self.co}/plans/table.json", '{"v": 2}\n')
        rc, out = self.run_main("deploy")
        self.assertEqual(rc, 1)
        self.assertIn(f"REFUSED {self.co}/plans/table.json: uncommitted edit", out)
        self.assertFalse(os.path.exists(f"{self.co}/BUILT-MARK"))

    def test_an_untracked_file_in_an_npm_source_is_refused(self):
        self.with_make("touch BUILT-MARK")
        for f in ("src/stale.ts", "e2e/old.spec.ts", "vite.config.local.ts", "tsconfig.extra.json"):
            write(f"{self.co}/{f}", "export const x = 1\n")
        rc, out = self.run_main("deploy")
        self.assertEqual(rc, 1)
        for f in ("src/stale.ts", "e2e/old.spec.ts", "vite.config.local.ts", "tsconfig.extra.json"):
            self.assertIn(f"REFUSED {self.co}/{f}: untracked file", out)
        self.assertFalse(os.path.exists(f"{self.co}/BUILT-MARK"))

    def test_untracked_files_the_npm_build_never_reads_pass(self):
        # Har's apps/gale-web holds dist backups and rollback scripts beside the build's inputs
        self.with_make("touch BUILT-MARK")
        write(f"{self.co}/dist.bak-b2f7-20261129/assets/index-Ym.js", "old\n")
        write(f"{self.co}/rollback-dist-b2f7-20261129.sh", "#!/bin/sh\n")
        rc, out = self.run_main("deploy")
        self.assertEqual(rc, 0, out)
        self.assertNotIn("untracked file", out)
        self.assertTrue(os.path.exists(f"{self.co}/BUILT-MARK"))

    # -- DEPLOYED_COMMIT (#37)

    def head(self):
        return subprocess.run(["git", "-C", self.co, "rev-parse", "HEAD"], capture_output=True,
                              text=True).stdout.strip()

    def test_deploy_writes_deployed_commit(self):
        write(f"{self.co}/DEPLOYED_COMMIT", "d82dfc8ce447261e0bf9aaa4dd47406f24073c8a\n")
        self.deployed()
        self.assertEqual(read(f"{self.co}/DEPLOYED_COMMIT"), self.head() + "\n")
        rc, d, out = self.diffs()
        self.assertEqual((rc, d), (0, []), out)

    def test_a_stale_deployed_commit_is_named(self):
        self.deployed()
        write(f"{self.co}/DEPLOYED_COMMIT", "d82dfc8ce447261e0bf9aaa4dd47406f24073c8a\n")
        self.assertDiff(f"{self.co}/DEPLOYED_COMMIT", "says d82dfc8ce447, the checkout is at")

    def test_a_missing_deployed_commit_is_named(self):
        self.deployed()
        os.remove(f"{self.co}/DEPLOYED_COMMIT")
        self.assertDiff(f"{self.co}/DEPLOYED_COMMIT", "says none")

    # -- long-running units (#35)

    def with_unit(self, start):
        """A unit 'svc.service' that runs tools/rx.py and the copied key.py, started at start (unix
        seconds; None: systemd cannot be asked; a string: that ActiveState with no start)."""
        write(self.map_path, self.map_text + f"unit system svc.service co:tools/rx.py {self.sys}/lib/key.py\n")
        orig = ds.unit_start
        if start is None:
            ds.unit_start = lambda scope, unit: None
        elif isinstance(start, str):
            ds.unit_start = lambda scope, unit: (start, None)
        else:
            ds.unit_start = lambda scope, unit: ("active", start)
        self.addCleanup(setattr, ds, "unit_start", orig)

    def test_a_unit_started_after_its_files_passes(self):
        import time
        self.with_unit(int(time.time()) + 60)
        self.deployed()
        rc, d, out = self.diffs()
        self.assertEqual((rc, d), (0, []), out)

    def test_a_file_changed_after_its_unit_started_is_named(self):
        import time
        t0 = int(time.time()) + 60
        self.with_unit(t0)
        self.deployed()
        os.utime(f"{self.co}/tools/rx.py", (t0 + 30, t0 + 30))
        d = self.assertDiff(f"{self.co}/tools/rx.py", "after svc.service started")
        self.assertIn("restart svc.service", "\n".join(d))
        self.assertFalse([x for x in d if x.startswith(f"DIFF {self.sys}/lib/key.py:")])

    def test_a_copy_replaced_after_its_unit_started_is_named(self):
        # #34's shape: the installed copy is new, the service still runs the old one
        import time
        t0 = int(time.time()) - 600
        self.with_unit(t0)
        self.deployed()  # writes key.py now, after the unit's start
        self.assertDiff(f"{self.sys}/lib/key.py", "after svc.service started")

    def test_a_change_in_the_start_second_passes(self):
        import time
        t0 = int(time.time()) + 60
        self.with_unit(t0)
        self.deployed()
        os.utime(f"{self.co}/tools/rx.py", (t0 + 0.9, t0 + 0.9))
        rc, d, out = self.diffs()
        self.assertEqual((rc, d), (0, []), out)

    def test_a_unit_that_is_not_running_is_named(self):
        self.with_unit("inactive")
        self.deployed()
        self.assertDiff("svc.service", "system unit is inactive, not running")

    def test_a_unit_systemd_cannot_answer_for_is_named(self):
        self.with_unit(None)
        self.deployed()
        self.assertDiff("svc.service", "systemd cannot be asked when it started")

    def test_the_manifest_records_each_units_start(self):
        import time
        t0 = int(time.time()) + 60
        self.with_unit(t0)
        self.deployed()
        man = json.loads(read(self.manifest))
        self.assertEqual(man["units"], [{
            "scope": "system", "unit": "svc.service", "job": False, "active_state": "active",
            "started": ds.iso(t0), "started_unix": t0,
            "files": [f"{self.co}/tools/rx.py", f"{self.sys}/lib/key.py"]}])

    # -- a station-only file (present)

    def test_a_present_file_is_checked_by_owner_and_mode_only(self):
        env = f"{self.sys}/etc/rt.env"
        write(self.map_path, self.map_text + f"present {env} {ME}:{MYGROUP} 0640\n")
        self.deployed()
        self.assertDiff(env, "missing (a station-only file")
        write(env, "GALE_RT_AREA=x\n", 0o640)
        rc, d, out = self.diffs()
        self.assertEqual((rc, d), (0, []), out)
        man = json.loads(read(self.manifest))
        self.assertNotIn(env, {f["running_path"] for f in man["files"]})  # never hashed or recorded
        write(env, "GALE_RT_AREA=y\n", 0o640)  # its contents change nothing
        rc, d, out = self.diffs()
        self.assertEqual((rc, d), (0, []), out)
        os.chmod(env, 0o644)
        self.assertDiff(env, "the map says")

    # -- unit files: daemon-reload

    def with_unit_dir(self):
        udir = f"{self.sys}/systemd"
        write(self.map_path, self.map_text + f"copy {udir}/rt.service co:tools/rx.py {ME}:{MYGROUP} 0644\n")
        orig_dirs, orig_run = ds.UNIT_DIRS, ds.run_cmd
        calls = []
        ds.UNIT_DIRS = lambda home: [("system", udir)]
        ds.run_cmd = lambda cmd, data=None, env=None: calls.append(cmd) if "systemctl" in cmd else orig_run(cmd, data, env)
        self.addCleanup(setattr, ds, "UNIT_DIRS", orig_dirs)
        self.addCleanup(setattr, ds, "run_cmd", orig_run)
        return udir, calls

    def test_a_changed_unit_file_reloads_systemd_and_starts_nothing(self):
        udir, calls = self.with_unit_dir()
        rc, out = self.run_main("deploy", "--dry-run")
        self.assertIn("WOULD RELOAD systemd (system)", out)
        self.assertEqual(calls, [])
        out = self.deployed()
        self.assertIn("RELOADED systemd (system)", out)
        self.assertEqual(calls, [["sudo", "-n", "systemctl", "daemon-reload"]])
        del calls[:]
        out = self.deployed()  # unchanged: no reload
        self.assertNotIn("RELOADED", out)
        self.assertEqual(calls, [])

    # -- a remote host (the Pi behind Har)

    def with_remote(self, env_text=None):
        """A remote 'pi' whose commands run here through sh -c, with no sudo, on paths under
        sys/pi: what ssh to the Pi does, minus the network."""
        pi = f"{self.sys}/pi"
        env = os.path.join(self.tmp, "upstream.env")
        write(env, env_text if env_text is not None else 'PIH=operator@pi.example.invalid\nPIO=""\n')
        own = f"{ME}:{MYGROUP}"
        write(self.map_path, self.map_text + (
            f"remote pi {env} PIH PIO\n"
            f"copy pi:{pi}/bin/draws-txwav co:tools/key.py {own} 0755\n"
            f"local pi:{pi}/bin/draws-txmeter\n"
            f"present pi:{pi}/etc/station.env {own} 0644\n"
            f"present pi:{pi}/etc/tx-enabled {own} 0644 optional\n"))
        write(f"{pi}/bin/draws-txmeter", "meter\n", 0o755)
        write(f"{pi}/etc/station.env", "RIG_MODEL=0\n", 0o644)
        orig_login, orig_sudo = ds.Remote.login, ds.Remote.sudo
        if env_text is None:
            ds.Remote.login = lambda self: ["sh", "-c"]
        ds.Remote.sudo = []
        self.addCleanup(setattr, ds.Remote, "login", orig_login)
        self.addCleanup(setattr, ds.Remote, "sudo", orig_sudo)
        return pi

    def test_a_remote_key_is_edited_there_and_only_hashes_and_values_come_back(self):
        """Remote.key: the one line changed, every other byte kept, the old file beside it with its mode, read back;
        what comes back is the two values and two hashes alone (docs/deploy-station.md, "The DRAWS Pi")."""
        pi = self.with_remote()
        text = "# station's own\nRIG_MODEL=0\nTX_ENABLE_FILE=/x/tx-enabled\r\nPTT_LEAD_MS=150\nPTT_TAIL_MS=100\nTAIL_NO_NL"
        write(f"{pi}/etc/station.env", text, 0o644)
        self.deployed()
        rem = ds.REMOTES["pi"]
        got = rem.key("check", f"{pi}/etc/station.env", "PTT_LEAD_MS")
        self.assertEqual((got["old"], got["new"]), ("150", "150"))
        got = rem.key("set", f"{pi}/etc/station.env", "PTT_LEAD_MS", "100", f"{pi}/etc/station.env.bak-fresh-T")
        self.assertEqual(set(got), {"old", "new", "sha_before", "sha_after"})
        self.assertEqual((got["old"], got["new"]), ("150", "100"))
        with open(f"{pi}/etc/station.env", "rb") as fh:
            after = fh.read()
        self.assertEqual(after, text.replace("PTT_LEAD_MS=150", "PTT_LEAD_MS=100").encode(), "every other byte kept")
        self.assertEqual(got["sha_before"], ds.sha256_bytes(text.encode()))
        self.assertEqual(got["sha_after"], ds.sha256_bytes(after))
        with open(f"{pi}/etc/station.env.bak-fresh-T", "rb") as fh:
            self.assertEqual(fh.read(), text.encode(), "the old file kept beside it, byte for byte")
        self.assertEqual(os.stat(f"{pi}/etc/station.env").st_mode & 0o777, 0o644)
        self.assertEqual(os.stat(f"{pi}/etc/station.env.bak-fresh-T").st_mode & 0o777, 0o644)
        # what the remote printed is the JSON of those four alone: nothing of the file
        r = rem.run(["python3", "-I", "-c", ds.KEY_PY, "check", f"{pi}/etc/station.env", "PTT_LEAD_MS", "-", "-"])
        self.assertEqual(set(json.loads(r.stdout)), {"old", "new", "sha_before", "sha_after"})
        self.assertNotIn(b"RIG_MODEL", r.stdout + r.stderr)
        # not exactly one line: refused; sudo -n refused: refused, nothing written
        write(f"{pi}/etc/two.env", "PTT_LEAD_MS=1\nPTT_LEAD_MS=2\n", 0o644)
        with self.assertRaises(ds.RemoteError) as cm:
            rem.key("set", f"{pi}/etc/two.env", "PTT_LEAD_MS", "100", None)
        self.assertIn("2 PTT_LEAD_MS= lines, not one", str(cm.exception))
        self.assertEqual(read(f"{pi}/etc/two.env"), "PTT_LEAD_MS=1\nPTT_LEAD_MS=2\n")
        ds.Remote.sudo = ["sh", "-c", 'echo "sudo: a password is required" >&2; exit 1', "sudo"]
        with self.assertRaises(ds.RemoteError) as cm:
            rem.key("set", f"{pi}/etc/station.env", "PTT_LEAD_MS", "90", None)
        self.assertIn("sudo: a password is required", str(cm.exception))
        with open(f"{pi}/etc/station.env", "rb") as fh:
            self.assertEqual(fh.read(), after)

    def test_a_remote_copy_is_deployed_recorded_and_verified(self):
        pi = self.with_remote()
        write(f"{pi}/bin/draws-txwav", "old txwav\n", 0o755)
        out = self.deployed()
        self.assertIn(f"COPIED pi:{pi}/bin/draws-txwav", out)
        self.assertEqual(read(f"{pi}/bin/draws-txwav"), "print('key')\n")
        baks = [f for f in os.listdir(f"{pi}/bin") if f.startswith("draws-txwav.bak-deploy-")]
        self.assertEqual([read(f"{pi}/bin/{b}") for b in baks], ["old txwav\n"])
        man = json.loads(read(self.manifest))
        files = {f["running_path"]: f for f in man["files"]}
        self.assertEqual(files[f"pi:{pi}/bin/draws-txwav"]["sha256"], ds.sha256_bytes(b"print('key')\n"))
        self.assertEqual(files[f"pi:{pi}/bin/draws-txmeter"]["sha256"], ds.sha256_bytes(b"meter\n"))
        self.assertNotIn(f"pi:{pi}/etc/station.env", files)
        rc, d, out = self.diffs()
        self.assertEqual((rc, d), (0, []), out)

    def test_a_remote_file_changed_after_the_deploy_is_named(self):
        pi = self.with_remote()
        self.deployed()
        write(f"{pi}/bin/draws-txwav", "hand-installed\n", 0o755)
        d = self.assertDiff(f"pi:{pi}/bin/draws-txwav", "differs from co:tools/key.py at HEAD")
        self.assertIn(f"DIFF pi:{pi}/bin/draws-txwav: differs from the manifest's sha256", d)
        write(f"{pi}/bin/draws-txmeter", "other meter\n", 0o755)
        self.assertDiff(f"pi:{pi}/bin/draws-txmeter", "differs from the manifest's sha256")

    def test_remote_station_only_files_are_stated_never_read(self):
        pi = self.with_remote()
        self.deployed()
        rem = ds.REMOTES["pi"]
        self.assertEqual(rem.stat_paths, {f"{pi}/etc/station.env", f"{pi}/etc/tx-enabled"})
        self.assertNotIn(f"{pi}/etc/tx-enabled", rem.hash_paths)
        with self.assertRaises(ds.RemoteError):
            ds.sha256_file(f"pi:{pi}/etc/tx-enabled")
        # absent: an optional present passes; there with its mode: passes; another mode: named
        rc, d, out = self.diffs()
        self.assertEqual((rc, d), (0, []), out)
        write(f"{pi}/etc/tx-enabled", "DUMMY_LOAD_CONFIRMED\n", 0o644)
        rc, d, out = self.diffs()
        self.assertEqual((rc, d), (0, []), out)
        # the probe stat'ed it and opened nothing: a readable file, and no hash came back for it
        ds.REMOTES["pi"].cache = None
        probed = ds.REMOTES["pi"].file(f"{pi}/etc/tx-enabled")
        self.assertEqual((probed["mode"], probed["sha256"]), (0o644, None))
        self.assertIsNotNone(ds.REMOTES["pi"].file(f"{pi}/bin/draws-txmeter")["sha256"])
        os.chmod(f"{pi}/etc/tx-enabled", 0o666)
        self.assertDiff(f"pi:{pi}/etc/tx-enabled", "the map says")
        os.remove(f"{pi}/etc/station.env")
        self.assertDiff(f"pi:{pi}/etc/station.env", "missing (a station-only file")

    def test_a_remote_bare_file_is_stated_recorded_by_name_and_never_hashed(self):
        """The Pi's chrony allow file holds the station LAN: verify stats it there, the manifest records it by name only,
        and the probe never opens it; Remote.sha256_root is --fresh's same-or-write read, never recorded."""
        pi = self.with_remote()
        write(self.map_path, read(self.map_path) + f"bare pi:{pi}/etc/lan.conf pi/allow.conf {ME}:{MYGROUP} 0644\n")
        write(f"{pi}/etc/lan.conf", "allow 192.0.2.0/24\n", 0o644)
        self.deployed()
        rem = ds.REMOTES["pi"]
        self.assertIn(f"{pi}/etc/lan.conf", rem.stat_paths)
        self.assertNotIn(f"{pi}/etc/lan.conf", rem.hash_paths)
        man = json.loads(read(self.manifest))
        f = {x["running_path"]: x for x in man["files"]}[f"pi:{pi}/etc/lan.conf"]
        self.assertEqual((f["kind"], f["sha256"], f["mode"]), ("bare", None, "0644"))
        self.assertNotIn("192.0.2", read(self.manifest))
        rc, d, out = self.diffs()
        self.assertEqual((rc, d), (0, []), out)
        self.assertEqual(rem.sha256_root(f"{pi}/etc/lan.conf"), ds.sha256_bytes(b"allow 192.0.2.0/24\n"))
        self.assertIsNone(rem.sha256_root(f"{pi}/etc/none.conf"))
        os.chmod(f"{pi}/etc/lan.conf", 0o600)
        self.assertDiff(f"pi:{pi}/etc/lan.conf", "the map says")
        os.remove(f"{pi}/etc/lan.conf")
        self.assertDiff(f"pi:{pi}/etc/lan.conf", "missing (a bare file")

    def test_a_remote_unit_file_change_reloads_the_remotes_systemd(self):
        pi = self.with_remote()
        write(self.map_path, read(self.map_path) + f"copy pi:{pi}/units/x.service co:plans/table.json {ME}:{MYGROUP} 0644\n")
        orig_dir, orig_reload = ds.REMOTE_UNIT_DIR, ds.Remote.daemon_reload
        calls = []
        ds.REMOTE_UNIT_DIR = f"{pi}/units/"
        ds.Remote.daemon_reload = lambda self: calls.append(self.name)
        self.addCleanup(setattr, ds, "REMOTE_UNIT_DIR", orig_dir)
        self.addCleanup(setattr, ds.Remote, "daemon_reload", orig_reload)
        rc, out = self.run_main("deploy", "--dry-run")
        self.assertIn("WOULD RELOAD systemd (pi)", out)
        out = self.deployed()
        self.assertIn("RELOADED systemd (pi)", out)
        self.assertEqual(calls, ["pi"])

    def test_a_remote_unit_runs_what_is_on_disk(self):
        import time
        pi = self.with_remote()
        write(self.map_path, read(self.map_path) +
              f"unit system pi:draws-rtpsend.service pi:{pi}/bin/draws-txmeter pi:{pi}/etc/station.env\n")
        t0 = int(time.time()) + 60
        orig = ds.Remote.unit_start
        ds.Remote.unit_start = lambda self, u: ("active", t0) if u == "draws-rtpsend.service" else None
        self.addCleanup(setattr, ds.Remote, "unit_start", orig)
        self.deployed()
        rc, d, out = self.diffs()
        self.assertEqual((rc, d), (0, []), out)
        os.utime(f"{pi}/etc/station.env", (t0 + 30, t0 + 30))  # stat'ed for its time, never read
        self.assertDiff(f"pi:{pi}/etc/station.env", "after pi:draws-rtpsend.service started")

    def test_an_unreachable_remote_is_named(self):
        self.with_remote(env_text="PIO=\n")  # no host: the real login() refuses
        rc, d, out = self.diffs()
        self.assertEqual(rc, 1)
        self.assertIn("DIFF pi:: remote pi: PIH is not set", out)

    def test_the_remote_login_is_draws_sends(self):
        env = os.path.join(self.tmp, "upstream.env")
        write(env, 'PIH=operator@pi.example.invalid\nPIO="-i $HOME/.ssh/k -o StrictHostKeyChecking=yes"\n')
        r = ds.Remote("pi", env, "PIH", "PIO")
        self.assertEqual(r.login(), ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
                                     "-i", os.path.expanduser("~/.ssh/k"), "-o", "StrictHostKeyChecking=yes",
                                     "operator@pi.example.invalid"])

    # -- enabled units and tmpfiles

    def with_enable(self, state, trigger=False):
        """A path unit 'go.path' the map enables, watching tmp/trigger; systemd's answers faked."""
        udir = f"{self.sys}/systemd"
        write(f"{udir}/go.path", f"[Path]\nPathExists={self.tmp}/trigger\nUnit=go.service\n")
        if trigger:
            write(f"{self.tmp}/trigger", "")
        write(self.map_path, self.map_text + "enable system go.path\n")
        calls = []
        orig = (ds.unit_state, ds.run_cmd, ds.UNIT_DIRS)
        ds.unit_state = lambda scope, unit: state
        ds.run_cmd = lambda cmd, data=None, env=None: calls.append(cmd) if "systemctl" in cmd else orig[1](cmd, data, env)
        ds.UNIT_DIRS = lambda home: [("system", udir), ("user", f"{self.sys}/user-units")]
        self.addCleanup(setattr, ds, "unit_state", orig[0])
        self.addCleanup(setattr, ds, "run_cmd", orig[1])
        self.addCleanup(setattr, ds, "UNIT_DIRS", orig[2])
        return calls

    def test_an_enabled_unit_is_enabled_and_started(self):
        calls = self.with_enable(("disabled", "inactive"))
        rc, out = self.run_main("deploy", "--dry-run")
        self.assertIn("WOULD ENABLE go.path", out)
        self.assertEqual(calls, [])
        out = self.deployed()
        self.assertIn("ENABLED go.path", out)
        self.assertEqual(calls, [["sudo", "-n", "systemctl", "enable", "--now", "go.path"]])
        self.assertDiff("go.path", "system unit is disabled, inactive: the map enables it")

    def test_an_enabled_unit_that_is_on_is_left_alone(self):
        calls = self.with_enable(("enabled", "active"))
        out = self.deployed()
        self.assertNotIn("ENABLED", out)
        self.assertEqual(calls, [])
        rc, d, out = self.diffs()
        self.assertEqual((rc, d), (0, []), out)

    def test_a_path_unit_whose_trigger_is_there_is_not_started(self):
        calls = self.with_enable(("disabled", "inactive"), trigger=True)
        rc, out = self.run_main("deploy", "--dry-run")
        self.assertIn(f"WOULD HOLD go.path: its trigger {self.tmp}/trigger is there", out)
        rc, out = self.run_main("deploy")
        self.assertEqual(rc, 1, out)
        self.assertIn(f"REFUSED enable go.path: its trigger {self.tmp}/trigger is there", out)
        self.assertEqual(calls, [])
        self.assertTrue(os.path.exists(self.manifest))  # the files went; only the start was held

    def test_an_enabled_unit_systemd_cannot_answer_for_is_named(self):
        self.with_enable(None)
        self.deployed()
        self.assertDiff("go.path", "enabled system unit: systemd cannot be asked")

    def test_a_changed_tmpfiles_file_is_applied_now(self):
        tdir = f"{self.sys}/tmpfiles.d"
        write(self.map_path, self.map_text + f"copy {tdir}/rt.conf co:plans/table.json {ME}:{MYGROUP} 0644\n")
        calls = []
        orig_dir, orig_run = ds.TMPFILES_DIR, ds.run_cmd
        ds.TMPFILES_DIR = tdir
        ds.run_cmd = lambda cmd, data=None, env=None: calls.append(cmd) if "systemd-tmpfiles" in cmd else orig_run(cmd, data, env)
        self.addCleanup(setattr, ds, "TMPFILES_DIR", orig_dir)
        self.addCleanup(setattr, ds, "run_cmd", orig_run)
        rc, out = self.run_main("deploy", "--dry-run")
        self.assertIn(f"WOULD CREATE from {tdir}/rt.conf", out)
        out = self.deployed()
        self.assertIn(f"CREATED from {tdir}/rt.conf", out)
        self.assertEqual(calls, [["sudo", "-n", "systemd-tmpfiles", "--create", f"{tdir}/rt.conf"]])
        del calls[:]
        self.deployed()
        self.assertEqual(calls, [])  # unchanged: not applied again

    # -- on-demand units (job lines)

    def with_job(self, state, start):
        write(self.map_path, self.map_text + "job system rt.service co:tools/rx.py\n")
        orig = ds.job_start
        ds.job_start = lambda scope, unit: None if state is None else (state, start)
        self.addCleanup(setattr, ds, "job_start", orig)

    def test_a_job_that_is_not_running_is_not_checked(self):
        import time
        self.with_job("inactive", int(time.time()) - 3600)  # last ran an hour ago; the file is newer
        self.deployed()
        rc, d, out = self.diffs()
        self.assertEqual((rc, d), (0, []), out)
        man = json.loads(read(self.manifest))
        self.assertTrue(man["units"][0]["job"])

    def test_a_running_job_whose_file_changed_after_its_start_is_named(self):
        import time
        t0 = int(time.time()) - 600
        self.with_job("activating", t0)  # a oneshot that runs is 'activating'
        self.deployed()
        self.assertDiff(f"{self.co}/tools/rx.py", "after rt.service started")

    def test_a_running_job_on_files_older_than_its_start_passes(self):
        import time
        self.with_job("activating", int(time.time()) + 60)
        self.deployed()
        rc, d, out = self.diffs()
        self.assertEqual((rc, d), (0, []), out)

    def test_a_job_systemd_cannot_answer_for_is_named(self):
        self.with_job(None, None)
        self.deployed()
        self.assertDiff("rt.service", "systemd cannot be asked when it started")

    # -- retired units

    def with_units(self, states):
        write(self.map_path, self.map_text + "retire user old.path\n")
        calls = []
        orig_state, orig_run = ds.unit_state, ds.run_cmd
        ds.unit_state = lambda scope, unit: states.get(unit)
        ds.run_cmd = lambda cmd, data=None, env=None: calls.append(cmd) if "systemctl" in cmd else orig_run(cmd, data, env)
        self.addCleanup(setattr, ds, "unit_state", orig_state)
        self.addCleanup(setattr, ds, "run_cmd", orig_run)
        return calls

    def test_a_retired_unit_is_disabled_and_verified_off(self):
        calls = self.with_units({"old.path": ("enabled", "active")})
        rc, out = self.run_main("deploy", "--dry-run")
        self.assertIn("WOULD DISABLE old.path", out)
        self.assertEqual(calls, [])
        out = self.deployed()
        self.assertIn("DISABLED old.path", out)
        self.assertEqual(calls, [["systemctl", "--user", "disable", "--now", "old.path"]])
        self.assertDiff("old.path", "retired user unit is enabled, active")

    def test_a_retired_unit_that_is_off_passes(self):
        calls = self.with_units({"old.path": ("disabled", "inactive")})
        self.deployed()
        self.assertEqual(calls, [])
        rc, d, out = self.diffs()
        self.assertEqual((rc, d), (0, []), out)

    def test_a_retired_unit_systemd_cannot_answer_for_fails(self):
        self.with_units({})
        self.deployed()
        self.assertDiff("old.path", "systemd cannot be asked")

    # -- running processes

    def fake_proc(self, target, content=None):
        """A /proc with one process whose exe points at target; content, when given, is what the
        process runs (an older build kept after its file was replaced)."""
        proc = os.path.join(self.tmp, "proc")
        os.makedirs(os.path.join(proc, "4242"))
        os.makedirs(os.path.join(proc, "self"))
        if content is not None:
            write(target, content, 0o755)
        os.symlink(target, os.path.join(proc, "4242", "exe"))
        orig = ds.PROC
        ds.PROC = proc
        self.addCleanup(setattr, ds, "PROC", orig)

    def test_a_process_on_the_current_build_passes(self):
        self.deployed()
        self.fake_proc(f"{self.co}/build/core")
        rc, d, out = self.diffs()
        self.assertEqual((rc, d), (0, []), out)

    def test_a_process_holding_a_replaced_build_is_named(self):
        self.deployed()
        self.fake_proc(f"{self.co}/build/core (deleted)", "core-build-0\n")
        self.assertDiff(f"{self.co}/build/core", "process 4242 runs an older build")

    def test_a_process_whose_exe_differs_is_named(self):
        self.deployed()
        self.fake_proc(f"{self.sys}/lib/bin/m110")
        write(f"{self.co}/build/m110", "modem-build-2\n", 0o755)
        self.deployed()
        os.remove(os.path.join(ds.PROC, "4242", "exe"))
        write(f"{self.tmp}/old-m110", "modem-build-1\n", 0o755)
        # the kernel's link names the path; what it opens is the old build
        orig = ds.sha256_file
        ds.sha256_file = lambda p: ds.sha256_bytes(b"modem-build-1\n") if p.endswith("/4242/exe") else orig(p)
        self.addCleanup(setattr, ds, "sha256_file", orig)
        os.symlink(f"{self.sys}/lib/bin/m110", os.path.join(ds.PROC, "4242", "exe"))
        self.assertDiff(f"{self.sys}/lib/bin/m110", "its /proc exe differs")

    # -- #106: a process that exits mid-check is not a stale build

    def proc_state(self, state):
        """Give the fake process 4242 a /proc stat line in this state (S running, Z zombie)."""
        write(os.path.join(ds.PROC, "4242", "stat"), f"4242 (m110a rx) {state} 1 4242 4242 0 -1\n")

    def hash_exe_as(self, fn):
        """Hash PROC/4242/exe with fn(path) instead of reading it; every other path as before."""
        orig = ds.sha256_file
        ds.sha256_file = lambda p: fn(p) if p.endswith("/4242/exe") else orig(p)
        self.addCleanup(setattr, ds, "sha256_file", orig)

    def test_a_process_that_exits_before_its_hash_is_left_out(self):
        self.deployed()
        self.fake_proc(f"{self.sys}/lib/bin/m110")
        self.proc_state("S")
        pid_dir = os.path.join(ds.PROC, "4242")

        def exits(p):  # the decoder exits between the readlink and the hash
            shutil.rmtree(pid_dir)
            return None
        self.hash_exe_as(exits)
        self.assertEqual(ds.running_exes({f"{self.sys}/lib/bin/m110"}), {})
        rc, d, out = self.diffs()
        self.assertEqual((rc, d), (0, []), out)

    def test_a_zombie_whose_exe_cannot_be_hashed_is_left_out(self):
        self.deployed()
        self.fake_proc(f"{self.sys}/lib/bin/m110")
        self.proc_state("Z")
        self.hash_exe_as(lambda p: None)
        rc, d, out = self.diffs()
        self.assertEqual((rc, d), (0, []), out)

    def test_a_live_process_whose_exe_cannot_be_hashed_is_named(self):
        self.deployed()
        self.fake_proc(f"{self.sys}/lib/bin/m110")
        self.proc_state("S")
        self.hash_exe_as(lambda p: None)
        self.assertDiff(f"{self.sys}/lib/bin/m110", "process 4242 is running and its /proc exe cannot be read")

    def test_a_live_process_on_a_replaced_build_is_named_when_its_hash_fails(self):
        self.deployed()
        self.fake_proc(f"{self.co}/build/core (deleted)", "core-build-0\n")
        self.proc_state("S")
        self.hash_exe_as(lambda p: None)
        self.assertDiff(f"{self.co}/build/core", "replaced since it started")

    def test_a_live_process_with_a_differing_sha_is_named(self):
        self.deployed()
        self.fake_proc(f"{self.sys}/lib/bin/m110")
        self.proc_state("S")
        self.hash_exe_as(lambda p: ds.sha256_bytes(b"modem-build-0\n"))
        self.assertDiff(f"{self.sys}/lib/bin/m110", "its /proc exe differs")

    def assertDiff(self, path, words):
        rc, d, out = self.diffs()
        self.assertEqual(rc, 1, out)
        hit = [x for x in d if x.startswith(f"DIFF {path}:") and words in x]
        self.assertTrue(hit, f"no DIFF for {path} with '{words}' in:\n{out}")
        return d

    def test_a_hand_installed_copy_is_named(self):
        # #34: gale-key's installed services.py went stale while the checkout moved on.
        self.deployed()
        write(f"{self.sys}/lib/key.py", "print('stale')\n", 0o755)
        d = self.assertDiff(f"{self.sys}/lib/key.py", "differs from co:tools/key.py at HEAD")
        self.assertIn(f"DIFF {self.sys}/lib/key.py: differs from the manifest's sha256", d)

    def test_an_uncommitted_edit_that_runs_is_named(self):
        self.deployed()
        write(f"{self.co}/tools/rx.py", "print('edited')\n")
        self.assertDiff(f"{self.co}/tools/rx.py", "uncommitted edit")

    def test_a_moved_checkout_is_named(self):
        self.deployed()
        write(f"{self.co}/plans/other.json", "{}\n")
        sh("git", "add", "plans/other.json", cwd=self.co)
        sh("git", "commit", "-q", "-m", "two", cwd=self.co)
        self.assertDiff(self.co, "the deploy recorded")

    def test_a_rebuilt_binary_is_named(self):
        # the core's case: the build in place changed and nothing recorded which build runs
        self.deployed()
        write(f"{self.co}/build/core", "core-build-2\n", 0o755)
        self.assertDiff(f"{self.co}/build/core", "differs from the manifest's sha256")

    def test_a_build_copy_behind_its_build_is_named(self):
        self.deployed()
        write(f"{self.co}/build/m110", "modem-build-2\n", 0o755)
        self.assertDiff(f"{self.sys}/lib/bin/m110", "differs from the build output")

    def test_an_extra_file_in_a_tree_is_named(self):
        self.deployed()
        write(f"{self.sys}/web/assets/old.js", "x\n")
        self.assertDiff(f"{self.sys}/web/assets/old.js", "not in the build output")

    def test_a_changed_local_file_is_named(self):
        self.deployed()
        write(f"{self.sys}/etc/station.conf", "local=2\n")
        self.assertDiff(f"{self.sys}/etc/station.conf", "differs from the manifest's sha256")

    def test_a_mode_change_is_named(self):
        self.deployed()
        os.chmod(f"{self.sys}/etc/table.json", 0o600)
        self.assertDiff(f"{self.sys}/etc/table.json", "owner or mode")

    def test_a_mode_other_than_the_maps_is_named_before_any_deploy(self):
        self.deployed()
        os.remove(self.manifest)
        os.chmod(f"{self.sys}/lib/key.py", 0o775)
        d = self.assertDiff(f"{self.sys}/lib/key.py", "the map says")
        self.assertIn(f"{ME}:{MYGROUP} 0755", "\n".join(d))

    def test_a_missing_file_is_named(self):
        self.deployed()
        os.remove(f"{self.sys}/etc/table.json")
        self.assertDiff(f"{self.sys}/etc/table.json", "missing")

    def test_a_changed_map_is_named(self):
        self.deployed()
        write(self.map_path, self.map_text + f"local {self.sys}/etc/second.conf\n")
        write(f"{self.sys}/etc/second.conf", "x\n")
        d = self.assertDiff(self.manifest, "the map changed")
        self.assertIn(f"DIFF {self.sys}/etc/second.conf: not in the manifest", d)

    def test_a_dropped_map_line_is_named(self):
        self.deployed()
        write(self.map_path, self.map_text.replace(f"local {self.sys}/etc/station.conf\n", ""))
        self.assertDiff(f"{self.sys}/etc/station.conf", "in the manifest, not in the map")

    def test_a_manifest_for_another_station_is_named(self):
        self.deployed()
        man = json.loads(read(self.manifest))
        man["station"] = "other"
        write(self.manifest, json.dumps(man))
        self.assertDiff(self.manifest, "for station other")

    def test_verify_changes_nothing(self):
        self.deployed()
        write(f"{self.sys}/lib/key.py", "print('stale')\n", 0o755)
        before = {}
        for d, _, files in os.walk(self.tmp):
            for f in files:
                p = os.path.join(d, f)
                before[p] = (read(p, "rb"), os.stat(p).st_mode)
        self.diffs()
        after = {}
        for d, _, files in os.walk(self.tmp):
            for f in files:
                p = os.path.join(d, f)
                after[p] = (read(p, "rb"), os.stat(p).st_mode)
        self.assertEqual(before, after)

    # -- the host and the way in

    def test_the_wrong_host_is_refused(self):
        me = socket.gethostname().split(".")[0]
        self.assertNotEqual(me, "fake")
        rc = ds.main(["verify", "--map", self.map_path, "--manifest", self.manifest, "--home", self.home])
        self.assertEqual(rc, 2)

    def test_map_by_base64(self):
        self.deployed()
        b64 = base64.b64encode(self.map_text.encode()).decode()
        out = io.StringIO()
        old, sys.stdout = sys.stdout, out
        try:
            rc = ds.main(["verify", "--map-b64", b64, "--manifest", self.manifest, "--home", self.home,
                          "--no-host-check"])
        finally:
            sys.stdout = old
        self.assertEqual(rc, 0, out.getvalue())

    def test_wrapper_parses_the_shipped_maps(self):
        repo = os.path.join(self.tmp, "shipped")
        for rel in ("scripts/deploy_station.sh", "tools/deploy_station.py", "tools/station_files.py",
                    "deploy/stations/gangleri.map", "deploy/stations/har.map"):
            target = os.path.join(repo, rel)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            shutil.copy(os.path.join(EXAMPLE, rel), target)
        wrapper = os.path.join(repo, "scripts", "deploy_station.sh")
        missing = subprocess.run([wrapper, "--parse", "--host", "gangleri"], capture_output=True, text=True)
        self.assertEqual(missing.returncode, 2)
        self.assertIn(ds.CONFIG, missing.stderr)
        write(os.path.join(repo, ds.CONFIG), json.dumps(CONFIG))
        for st in ("gangleri", "har"):
            r = subprocess.run([wrapper, "--parse", "--host", st],
                               capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertTrue(r.stdout.strip())
        for bad in (["--verify", "--host", "no/such"], ["--verify", "gangleri"], ["--verify", "--host"],
                    ["--verify"]):
            r = subprocess.run([os.path.join(REPO, "scripts", "deploy_station.sh"), *bad],
                               capture_output=True, text=True)
            self.assertEqual(r.returncode, 2, bad)


# ---- the deploy-owned runtime: Gangleri's node for the round trip ---------------------------

PIN_SHIPPED = os.path.join(REPO, "deploy", "runtimes", "node-linux-x64.pin")


def tarball(stem, version, extra=None):
    """A runtime tarball as nodejs.org lays one out: STEM/bin/node (prints version), npm and npx."""
    buf = io.BytesIO()
    files = {f"{stem}/bin/node": f"#!/bin/sh\necho {version}\n",
             f"{stem}/bin/npm": "#!/bin/sh\nexit 0\n",
             f"{stem}/bin/npx": "#!/bin/sh\nexit 0\n",
             f"{stem}/LICENSE": "fake\n"}
    files.update(extra or {})
    with tarfile.open(fileobj=buf, mode="w:xz") as tf:
        for name, text in sorted(files.items()):
            b = text.encode()
            ti = tarfile.TarInfo(name)
            ti.size, ti.mode, ti.mtime = len(b), 0o755, 1
            tf.addfile(ti, io.BytesIO(b))
    return buf.getvalue()


def pin_text(version, data, stem=None):
    stem = stem or f"node-{version}-linux-x64"
    return (f"# a test pin\nversion {version}\nfile {stem}.tar.xz\nsha256 {ds.sha256_bytes(data)}\n"
            f"url https://example.invalid/dist/{version}/{stem}.tar.xz\n")


LOCK = {"name": "web", "lockfileVersion": 3, "packages": {
    "": {"name": "web"},
    "node_modules/@playwright/test": {"version": "1.65.1", "dependencies": {"playwright": "1.65.1"},
                                      "engines": {"node": ">=20"}},
    "node_modules/playwright": {"version": "1.65.1", "dependencies": {"playwright-core": "1.65.1"},
                                "optionalDependencies": {"fsevents": "2.3.2"}, "engines": {"node": ">=20"}},
    "node_modules/playwright-core": {"version": "1.65.1", "engines": {"node": ">=20"}},
    "node_modules/fsevents": {"version": "2.3.2", "optional": True, "os": ["darwin"]},
    "node_modules/ws": {"version": "8.23.0", "engines": {"node": ">=10.0.0"}},
    "node_modules/vite": {"version": "6.4.6", "dev": True, "engines": {"node": "^18.0.0 || ^20.0.0 || >=22.0.0"}}}}


class PinAndRanges(unittest.TestCase):
    def test_the_shipped_pin_parses(self):
        pin = ds.read_pin(read(PIN_SHIPPED), "node-linux-x64.pin")
        self.assertRegex(pin["version"], r"^v(2[0-9]|[3-9][0-9])\.")      # Node 20 or later
        self.assertEqual(pin["stem"], f"node-{pin['version']}-linux-x64")
        self.assertTrue(pin["url"].startswith(f"https://nodejs.org/dist/{pin['version']}/"))
        self.assertIn("SHASUMS256.txt", read(PIN_SHIPPED))   # the sha256's source is cited

    def test_bad_pins_are_refused(self):
        good = pin_text("v22.1.0", b"x")
        ds.read_pin(good)
        for text, words in (
                (good.replace("version v22.1.0\n", ""), "no version"),
                (good + "version v22.1.0\n", "once each"),
                (good.replace("version v22.1.0", "version 22"), "vMAJOR.MINOR.PATCH"),
                (re.sub(r"sha256 \w+", "sha256 abc", good), "64 lower-case hex"),
                (good.replace("https://", "http://"), "url must be https"),
                (good.replace("linux-x64.tar.xz\nsha", "linux-x64.zip\nsha"), "file must be"),
                (good.replace("version v22.1.0", "version v22.2.0"), "does not name version")):
            with self.subTest(words=words):
                with self.assertRaises(ds.PinError) as cm:
                    ds.read_pin(text)
                self.assertIn(words, str(cm.exception))

    def test_engines_ranges(self):
        for v, rng, want in (("v22.23.5", ">=20", True), ("v18.19.1", ">=20", False),
                             ("v20.0.0", ">=20", True), ("v22.23.5", ">=10.0.0", True),
                             ("v18.19.1", "^18.0.0 || ^20.0.0 || >=22.0.0", True),
                             ("v21.1.0", "^18.0.0 || ^20.0.0 || >=22.0.0", False),
                             ("v22.23.5", "^18.0.0 || ^20.0.0 || >=22.0.0", True),
                             ("v22.23.5", ">=18 <23", True), ("v23.0.0", ">=18 <23", False),
                             ("v20.5.0", "~20.4.0", False), ("v20.4.9", "~20.4.0", True),
                             ("v14.17.0", ">=14.17", True), ("v14.16.9", ">=14.17", False),
                             ("v22.1.0", "22", True), ("v22.1.0", "22.x", True), ("v23.1.0", "22.x", False),
                             ("v22.1.0", "*", True), ("v22.1.0", ">21", True), ("v21.9.0", ">21", False)):
            with self.subTest(v=v, rng=rng):
                self.assertIs(ds.satisfies(v, rng), want)
        self.assertIsNone(ds.satisfies("v22.1.0", "1.2 - nonsense"))

    def test_lock_closure_follows_dependencies_as_npm_resolves_them(self):
        lock = {"packages": {"node_modules/a": {"dependencies": {"b": "1", "c": "1"}},
                             "node_modules/a/node_modules/b": {"version": "2"},   # a's own b
                             "node_modules/b": {"version": "1"},
                             "node_modules/c": {"optionalDependencies": {"d": "1"}},
                             "node_modules/d": {}}}
        self.assertEqual(sorted(ds.lock_closure(lock, ["a"])),
                         ["node_modules/a", "node_modules/a/node_modules/b", "node_modules/c"])
        got = ds.lock_closure(LOCK, ["@playwright/test", "ws"])
        self.assertEqual(sorted(got), ["node_modules/@playwright/test", "node_modules/playwright",
                                       "node_modules/playwright-core", "node_modules/ws"])

    def test_runtime_and_node_lines(self):
        head = "station s1\nrepo r ~/r\nmake r npm apps/web\n"
        m = ds.parse_map(head + "runtime node ~/rt r:deploy/node.pin\nnode r:apps/web @playwright/test ws\n"
                         "local /etc/x\n", "/home/u", "t.map")
        rt = [e for e in m["entries"] if e["kind"] == "runtime"]
        self.assertEqual([(e["name"], e["run"], e["dir_token"], e["repo"], e["src"]) for e in rt],
                         [("node", "/home/u/rt", "~/rt", "r", "deploy/node.pin")])
        mk = m["makes"][0]
        self.assertIs(mk["runtime"], rt[0])
        self.assertEqual(mk["node"]["packages"], ["@playwright/test", "ws"])
        for body, words in (("runtime node ~/rt\n", "'runtime NAME DIR REPO:PIN'"),
                            ("runtime Node ~/rt r:p\n", "'runtime NAME DIR REPO:PIN'"),
                            ("runtime node ~/rt q:p\n", "repo q is not declared"),
                            ("runtime node ~/rt r:../p\n", "relative to the repo"),
                            ("runtime node rt r:p\n", "must be absolute"),
                            ("runtime node ~/rt r:p\nruntime node ~/rt2 r:p\n", "runtime node named twice"),
                            ("runtime node ~/rt r:p\nlocal ~/rt\n", "mapped twice"),
                            ("node r:apps/web\n", "'node REPO:DIR PACKAGE...'"),
                            ("node r:apps/web Bad;name\n", "'node REPO:DIR PACKAGE...'"),
                            ("runtime node ~/rt r:p\nnode r:apps/other ws\n", "no 'make r npm apps/other'"),
                            ("node r:apps/web ws\n", "needs a 'runtime node' line")):
            with self.subTest(body=body):
                with self.assertRaises(ds.MapError) as cm:
                    ds.parse_map(head + body + "local /etc/x\n", "/home/u", "t.map")
                self.assertIn(words, str(cm.exception))

    def test_the_npm_step_builds_with_the_runtimes_npm_and_node(self):
        tmp = tempfile.mkdtemp(prefix="rt-npm-")
        self.addCleanup(shutil.rmtree, tmp)
        sh("git", "init", "-q", "-b", "main", cwd=tmp)
        write(f"{tmp}/p.pin", pin_text("v22.1.0", b"x"))
        sh("git", "add", "p.pin", cwd=tmp)
        sh("git", "-c", "user.email=t@example.invalid", "-c", "user.name=t", "commit", "-q", "-m", "p", cwd=tmp)
        m = ds.parse_map(f"station s\nrepo r {tmp}\nmake r npm web\nruntime node /opt/rt r:p.pin\nlocal /x\n",
                         "/h", "t.map")
        cmds = ds.make_cmds(m["makes"][0], {"r": ds.Checkout(tmp)})
        b = "/opt/rt/node-v22.1.0-linux-x64/bin"
        self.assertEqual([c[0][:5] for c in cmds], [["nice", "-n", "19", "env", f"PATH={b}:{os.environ['PATH']}"]] * 2)
        self.assertEqual([c[0][5:] for c in cmds], [[f"{b}/npm", "ci", "--no-audit", "--no-fund"],
                                                    [f"{b}/npm", "run", "build"]])


class ShippedRuntime(unittest.TestCase):
    """Gangleri's map pins the round trip's node; Har runs no Playwright, so it has none."""

    def setUp(self):
        isolate_station_files(self)

    def test_gangleri_supplies_node_and_har_does_not(self):
        g = ds.parse_map(ds.load_map(os.path.join(STATIONS, "gangleri.map"), CONFIG), "/home/stationa", "gangleri.map")
        rt = [e for e in g["entries"] if e["kind"] == "runtime"]
        self.assertEqual([(e["name"], e["run"], e["repo"], e["src"]) for e in rt],
                         [("node", "/home/stationa/.local/lib/greybeard-ale/runtimes", "greybeard-ale",
                           "deploy/runtimes/node-linux-x64.pin")])
        web = [mk for mk in g["makes"] if mk["recipe"] == "npm"]
        self.assertEqual([mk["args"] for mk in web], [["apps/gale-web"]])
        self.assertIs(web[0]["runtime"], rt[0])
        self.assertEqual(web[0]["node"]["packages"], ["@playwright/test", "ws"])
        tracked = subprocess.run(["git", "-C", REPO, "ls-files"], capture_output=True, text=True).stdout.split()
        self.assertIn("deploy/runtimes/node-linux-x64.pin", tracked)
        h = ds.parse_map(ds.load_map(os.path.join(STATIONS, "har.map"), CONFIG), "/home/stationb", "har.map")
        self.assertEqual([e for e in h["entries"] if e["kind"] == "runtime"], [])
        self.assertFalse(any(mk.get("node") or mk.get("runtime") for mk in h["makes"]))

    def test_the_pinned_node_meets_what_t3_runs(self):
        g = ds.parse_map(ds.load_map(os.path.join(STATIONS, "gangleri.map"), CONFIG), "/home/stationa", "gangleri.map")
        pin = ds.read_pin(read(PIN_SHIPPED))
        lock = json.loads(read(os.path.join(REPO, "apps", "gale-web", "package-lock.json")))
        nd = next(mk["node"] for mk in g["makes"] if mk.get("node"))
        need = ds.lock_closure(lock, nd["packages"])
        self.assertIn("node_modules/playwright-core", need)
        for k, ent in need.items():
            rng = (ent.get("engines") or {}).get("node")
            if rng:
                with self.subTest(package=k, engines=rng):
                    self.assertIs(ds.satisfies(pin["version"], rng), True)
        self.assertIs(ds.satisfies("v18.19.1", need["node_modules/playwright-core"]["engines"]["node"]), False)

    def test_a_stop_leaves_t3_time_for_restore(self):
        # T3's RESTORE after SIGTERM can take about 290 s; the preflight (t2) edits nothing
        def stop(name):
            mt = re.search(r"(?m)^TimeoutStopSec=(\d+)$", ds.render(read(os.path.join(EXAMPLE, "deploy", "units", name)), CONFIG))
            return int(mt.group(1)) if mt else None
        self.assertGreaterEqual(stop("gale-roundtrip.service"), 330)
        self.assertIsNone(stop("gale-roundtrip-preflight.service"))

    def test_the_helper_runs_from_stdin_as_ssh_verify_sends_it(self):
        # deploy_station.sh --ssh HOST --verify|--parse: `python3 -I -` with the helper on stdin (T2)
        b64 = base64.b64encode(ds.load_map(os.path.join(STATIONS, "gangleri.map"), CONFIG).encode()).decode()
        with tempfile.TemporaryFile() as fh:
            fh.write(ds.sf.bundled_helper())
            fh.seek(0)
            r = subprocess.run([sys.executable, "-I", "-", "parse", "--map-b64", b64, "--home", "/home/stationa"],
                               stdin=fh, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("runtime\t/home/stationa/.local/lib/greybeard-ale/runtimes\tgreybeard-ale:deploy/runtimes/"
                      "node-linux-x64.pin", r.stdout)

    def test_round_trip_units_run_the_pinned_node(self):
        pin = ds.read_pin(read(PIN_SHIPPED))
        b = f"/home/stationa/.local/lib/greybeard-ale/runtimes/{pin['stem']}/bin"
        for name in ("gale-roundtrip.service", "gale-roundtrip-preflight.service"):
            with self.subTest(unit=name):
                text = ds.render(read(os.path.join(EXAMPLE, "deploy", "units", name)), CONFIG)
                paths = re.findall(r"(?m)^Environment=PATH=(\S+)$", text)
                self.assertEqual(paths, [f"{b}:{ds.SYSTEMD_PATH}"])


class RuntimeStation(unittest.TestCase):
    """A fake station with a runtime line and a node line: install, refusals, verify, and the deploy
    from saga over a fake ssh (bash -c), whose stdin carries the helper and the tarball."""
    setUp_station = FakeStation.setUp
    run_main = FakeStation.run_main
    diffs = FakeStation.diffs

    V = "v22.1.0"

    def setUp(self):
        self.setUp_station()
        co = self.co
        self.data = tarball(f"node-{self.V}-linux-x64", self.V)
        write(f"{co}/deploy/runtimes/node.pin", pin_text(self.V, self.data))
        write(f"{co}/web/package.json", '{"name": "web"}\n')
        write(f"{co}/web/package-lock.json", json.dumps(LOCK, indent=1) + "\n")
        write(f"{co}/.gitignore", "build/\ndist/\nnode_modules/\n")
        sh("git", "add", "-A", cwd=co)
        sh("git", "commit", "-q", "-m", "runtime", cwd=co)
        for k, ent in LOCK["packages"].items():
            if k.startswith("node_modules/") and not ent.get("optional"):
                write(f"{co}/web/{k}/package.json", json.dumps({"version": ent["version"]}))
        self.map_text = self.map_text.replace("repo co ~/co\n", "repo co ~/co\nmake co npm web\n") + (
            "runtime node ~/rt co:deploy/runtimes/node.pin\n"
            "node co:web @playwright/test ws\n")
        write(self.map_path, self.map_text)
        self.rt = os.path.join(self.home, "rt", f"node-{self.V}-linux-x64")
        self.cache = os.path.join(self.tmp, "cache")

    def deploy(self, payloads=None, dry=False):
        m = ds.parse_map(self.map_text, self.home, "fake.map")
        out = io.StringIO()
        rc = ds.deploy(m, self.map_text, "fake.map", self.manifest, ds.open_checkouts(m), dry, out, payloads)
        return rc, out.getvalue()

    def installed(self):
        rc, out = self.deploy({"node": self.data})
        self.assertEqual(rc, 0, out)
        return out

    # -- on the station

    def test_without_the_runtime_a_deploy_refuses_and_changes_nothing(self):
        rc, out = self.deploy()
        self.assertEqual(rc, 1)
        self.assertIn(f"REFUSED {self.rt}: node {self.V} is not installed", out)
        self.assertIn("the station never downloads it", out)
        self.assertFalse(os.path.exists(self.rt))
        self.assertFalse(os.path.exists(self.manifest))
        self.assertFalse(os.path.exists(f"{self.sys}/lib/key.py"))

    def test_a_dry_run_names_the_install_and_changes_nothing(self):
        rc, out = self.deploy(dry=True)
        self.assertEqual(rc, 0, out)
        self.assertIn(f"WOULD INSTALL node {self.V} at {self.rt} (from saga)", out)
        self.assertFalse(os.path.exists(os.path.join(self.home, "rt")))

    def test_the_runtime_sent_is_installed_recorded_and_verified(self):
        out = self.installed()
        self.assertIn(f"INSTALLED node {self.V} at {self.rt}", out)
        self.assertIn("BUILT co npm web", out)
        self.assertEqual(subprocess.run([f"{self.rt}/bin/node", "--version"], capture_output=True,
                                        text=True).stdout.strip(), self.V)
        mark = json.loads(read(f"{self.rt}/{ds.RUNTIME_MARK}"))
        self.assertEqual(mark["sha256"], ds.sha256_bytes(self.data))
        man = json.loads(read(self.manifest))
        rec = [f for f in man["files"] if f["kind"] == "runtime"]
        self.assertEqual([(f["running_path"], f["sha256"]) for f in rec],
                         [(f"{self.rt}/bin/node", mark["bin_sha256"])])
        rc, d, out = self.diffs()
        self.assertEqual((rc, d), (0, []), out)
        # idempotent on the station: a second deploy with nothing sent keeps the same install
        rc, out = self.deploy()
        self.assertEqual(rc, 0, out)
        self.assertNotIn("INSTALLED", out)

    def test_a_tarball_that_is_not_this_checkouts_pin_is_refused(self):
        other = tarball(f"node-{self.V}-linux-x64", self.V, {f"node-{self.V}-linux-x64/extra": "x\n"})
        rc, out = self.deploy({"node": other})
        self.assertEqual(rc, 1)
        self.assertIn(f"the tarball sent has sha256 {ds.sha256_bytes(other)}, this checkout's pin", out)
        self.assertFalse(os.path.exists(self.rt))

    def test_a_tarball_with_a_file_outside_its_directory_installs_nothing(self):
        e = {"name": "node", "run": os.path.join(self.home, "rt")}
        bad = tarball(f"node-{self.V}-linux-x64", self.V, {"elsewhere/x": "x\n"})
        pin = ds.read_pin(pin_text(self.V, bad))
        with self.assertRaises(RuntimeError) as cm:
            ds.install_runtime(e, pin, bad, "T")
        self.assertIn("elsewhere/x is outside", str(cm.exception))
        self.assertFalse(os.path.exists(self.rt))

    def test_an_old_version_is_kept_when_the_pin_moves(self):
        self.installed()
        v2 = "v22.2.0"
        data2 = tarball(f"node-{v2}-linux-x64", v2)
        write(f"{self.co}/deploy/runtimes/node.pin", pin_text(v2, data2))
        sh("git", "commit", "-q", "-am", "pin v2", cwd=self.co)
        rc, out = self.deploy({"node": data2})
        self.assertEqual(rc, 0, out)
        self.assertTrue(os.path.isfile(f"{self.rt}/bin/node"))
        self.assertTrue(os.path.isfile(os.path.join(self.home, "rt", f"node-{v2}-linux-x64", "bin", "node")))
        rc, d, out = self.diffs()
        self.assertEqual((rc, d), (0, []), out)

    # -- the guard: the node line

    def test_a_pin_below_the_engines_is_refused_before_anything_is_built(self):
        old = "v18.19.1"
        data = tarball(f"node-{old}-linux-x64", old)
        write(f"{self.co}/deploy/runtimes/node.pin", pin_text(old, data))
        sh("git", "commit", "-q", "-am", "pin 18", cwd=self.co)
        orig = ds.make_cmds
        built = []
        ds.make_cmds = lambda mk, cos: built.append(mk) or []
        self.addCleanup(setattr, ds, "make_cmds", orig)
        rc, out = self.deploy({"node": data})
        self.assertEqual(rc, 1)
        for pkg in ("@playwright/test", "playwright", "playwright-core"):
            self.assertIn(f"node {old} does not meet {pkg}'s engines.node '>=20'", out)
        self.assertNotIn("ws's engines", out)
        self.assertEqual(built, [])
        self.assertFalse(os.path.exists(os.path.join(self.home, "rt")))

    def assertDiff(self, path, words):
        rc, d, out = self.diffs()
        self.assertEqual(rc, 1, out)
        self.assertTrue(any(ln.startswith(f"DIFF {path}:") and words in ln for ln in d), out)

    def test_a_package_that_is_not_the_lockfiles_is_named(self):
        self.installed()
        write(f"{self.co}/web/node_modules/ws/package.json", '{"version": "8.0.0"}')
        self.assertDiff(f"{self.co}/web/node_modules/ws", "installed 8.0.0, package-lock.json says 8.23.0")

    def test_a_missing_package_t3_needs_is_named_and_an_absent_optional_one_is_not(self):
        self.installed()
        os.remove(f"{self.co}/web/node_modules/playwright-core/package.json")
        rc, d, out = self.diffs()
        self.assertIn(f"DIFF {self.co}/web/node_modules/playwright-core: not installed", out)
        self.assertNotIn("fsevents", out)

    def test_a_missing_package_refuses_the_deploy_before_it_copies(self):
        os.remove(f"{self.co}/web/node_modules/ws/package.json")
        rc, out = self.deploy({"node": self.data})
        self.assertEqual(rc, 1)
        self.assertIn(f"REFUSED {self.co}/web/node_modules/ws: not installed", out)
        self.assertFalse(os.path.exists(f"{self.sys}/lib/key.py"))

    def test_a_changed_node_is_named(self):
        self.installed()
        write(f"{self.rt}/bin/node", "#!/bin/sh\necho v18.19.1\n", 0o755)
        self.assertDiff(f"{self.rt}/bin/node", "reports v18.19.1, the pin says v22.1.0")
        self.assertDiff(f"{self.rt}/bin/node", "differs from what the deploy unpacked")
        self.assertDiff(f"{self.rt}/bin/node", "differs from the manifest's sha256")

    def test_a_missing_npx_is_named(self):
        self.installed()
        os.remove(f"{self.rt}/bin/npx")
        self.assertDiff(f"{self.rt}/bin/npx", "missing or not executable")

    def test_a_runtime_from_another_tarball_is_named(self):
        self.installed()
        mark = json.loads(read(f"{self.rt}/{ds.RUNTIME_MARK}"))
        mark["sha256"] = "0" * 64
        write(f"{self.rt}/{ds.RUNTIME_MARK}", json.dumps(mark))
        self.assertDiff(f"{self.rt}/bin/node", "was unpacked from a tarball with sha256 000000000000")

    # -- on saga: fetch, check, send

    def test_fetch_checks_the_sha256_before_anything_uses_it(self):
        pin = ds.read_pin(pin_text(self.V, self.data))
        src = os.path.join(self.tmp, "mirror", pin["file"])
        os.makedirs(os.path.dirname(src))
        with open(src, "wb") as fh:
            fh.write(self.data)
        out = io.StringIO()
        path = ds.fetch_runtime(pin, self.cache, out, url="file://" + src)
        self.assertEqual(path, os.path.join(self.cache, pin["file"]))
        self.assertEqual(ds.sha256_file(path), pin["sha256"])
        self.assertIn("FETCHED", out.getvalue())
        # cached and matching: not fetched again
        os.remove(src)
        self.assertEqual(ds.fetch_runtime(pin, self.cache, io.StringIO(), url="file://" + src), path)
        # a dry run that would fetch fetches nothing
        out = io.StringIO()
        self.assertIsNone(ds.fetch_runtime(pin, os.path.join(self.tmp, "c2"), out, dry=True))
        self.assertIn("WOULD FETCH", out.getvalue())
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "c2")))

    def test_a_fetched_tarball_that_is_not_the_pins_is_refused_and_kept_aside(self):
        pin = ds.read_pin(pin_text(self.V, self.data))
        src = os.path.join(self.tmp, "mirror", pin["file"])
        write(src, "not the release\n")
        with self.assertRaises(RuntimeError) as cm:
            ds.fetch_runtime(pin, self.cache, io.StringIO(), url="file://" + src)
        self.assertIn(f"the pin says {pin['sha256']}", str(cm.exception))
        self.assertIn("nothing was sent", str(cm.exception))
        self.assertFalse(os.path.exists(os.path.join(self.cache, pin["file"])))
        self.assertEqual(len([f for f in os.listdir(self.cache) if ".bad-" in f]), 1)

    def test_a_cached_tarball_that_is_not_the_pins_is_refused_and_left_alone(self):
        pin = ds.read_pin(pin_text(self.V, self.data))
        write(os.path.join(self.cache, pin["file"]), "tampered\n")
        with self.assertRaises(RuntimeError) as cm:
            ds.fetch_runtime(pin, self.cache, io.StringIO())
        self.assertIn("cached", str(cm.exception))
        self.assertEqual(read(os.path.join(self.cache, pin["file"])), "tampered\n")

    def test_the_stream_round_trips_and_refuses_damage(self):
        helper = b"print('helper')\n"
        s = ds.frame_stream(helper, [("node", b"abc"), ("other", b"")])
        n, rest = s.split(b"\n", 1)
        self.assertEqual(rest[:int(n)], helper)
        self.assertEqual(ds.read_payloads(io.BytesIO(rest[int(n):])), {"node": b"abc", "other": b""})
        self.assertEqual(ds.read_payloads(io.BytesIO(ds.frame_stream(helper, [])[len(n) + 1 + int(n):])), {})
        body = rest[int(n):]
        for damaged, words in ((body[:-1], "2 of 3 bytes"), (body + b"x", "bytes after the last payload"),
                               (body.replace(b"abc", b"abd"), "its header says"), (b"", "no payload header")):
            with self.subTest(words=words):
                with self.assertRaises(ValueError) as cm:
                    ds.read_payloads(io.BytesIO(damaged))
                self.assertIn(words, str(cm.exception))

    def test_boot_runs_the_helper_that_leads_the_stream(self):
        helper = b"import sys\nprint(sys.argv[1:], __name__)\nprint(sys.stdin.buffer.read().decode())\n"
        r = subprocess.run([sys.executable, "-I", "-c", ds.BOOT, "a", "b"],
                           input=ds.frame_stream(helper, [("node", b"PAYLOAD")]), capture_output=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        lines = r.stdout.decode().splitlines()
        self.assertEqual(lines[0], "['a', 'b'] __main__")
        self.assertIn('"name": "node"', lines[1])
        self.assertEqual(lines[2], "PAYLOAD")

    def fake_ssh(self):
        """ssh as bash -c on this host: every call recorded, the deploy's own output to a log."""
        calls, log = [], os.path.join(self.tmp, "remote.log")
        orig = ds.ssh_argv

        def argv(host, cmd):
            calls.append(cmd)
            return ["bash", "-c", cmd + (f" >>{shlex.quote(log)} 2>&1" if "--runtime-stdin" in cmd else "")]
        ds.ssh_argv = argv
        self.addCleanup(setattr, ds, "ssh_argv", orig)
        return calls, log

    def ssh_deploy(self, dry=False):
        out = io.StringIO()
        rc = ds.ssh_deploy(self.map_text, "fake.map", "fake", dry,
                           ["--manifest", self.manifest, "--home", self.home, "--no-host-check"],
                           self.cache, self.co, out)
        return rc, out.getvalue()

    def test_a_deploy_from_saga_sends_the_runtime_once(self):
        calls, log = self.fake_ssh()
        write(os.path.join(self.cache, f"node-{self.V}-linux-x64.tar.xz"), "")
        with open(os.path.join(self.cache, f"node-{self.V}-linux-x64.tar.xz"), "wb") as fh:
            fh.write(self.data)
        rc, out = self.ssh_deploy()
        self.assertEqual(rc, 0, out + read(log))
        self.assertIn(f"SENDING node-{self.V}-linux-x64.tar.xz", out)
        self.assertIn(f"INSTALLED node {self.V} at {self.rt}", read(log))
        self.assertTrue(os.path.isfile(f"{self.rt}/bin/node"))
        self.assertEqual(len(calls), 2)               # the probe, then the deploy
        rc, d, vout = self.diffs()
        # the station's helper writes DEPLOYED_COMMIT for greybeard-ale, which this fake has not got
        self.assertEqual([ln for ln in d if "DEPLOYED_COMMIT" not in ln], [], vout)
        # again: the station has it at the pin's sha256, so nothing is sent
        rc, out = self.ssh_deploy()
        self.assertEqual(rc, 0, out + read(log))
        self.assertIn(f"RUNTIME node {self.V}: already on fake, not sent", out)
        self.assertNotIn("SENDING", out)
        self.assertEqual(read(log).count("INSTALLED"), 1)

    def test_a_dry_run_from_saga_sends_nothing(self):
        calls, log = self.fake_ssh()
        rc, out = self.ssh_deploy(dry=True)
        self.assertEqual(rc, 0, out + (read(log) if os.path.exists(log) else ""))
        self.assertIn("WOULD FETCH", out)
        self.assertIn(f"WOULD SEND node-{self.V}-linux-x64.tar.xz to fake", out)
        self.assertIn("WOULD INSTALL", read(log))
        self.assertFalse(os.path.exists(self.cache))
        self.assertFalse(os.path.exists(os.path.join(self.home, "rt")))

    def test_saga_refuses_a_bad_cache_and_sends_nothing(self):
        calls, log = self.fake_ssh()
        write(os.path.join(self.cache, f"node-{self.V}-linux-x64.tar.xz"), "tampered\n")
        rc, out = self.ssh_deploy()
        self.assertEqual(rc, 1)
        self.assertIn("REFUSED cached", out)
        self.assertIn("refused on saga, nothing was sent", out)
        self.assertEqual(len(calls), 1)               # the probe only: no deploy ran
        self.assertFalse(os.path.exists(os.path.join(self.home, "rt")))


class SagaMainGuard(unittest.TestCase):
    """Issue #230: every station and munin deploy path refuses, before it changes anything, a greybeard-ale commit
    that is not an ancestor of saga's main, and says so (tools/fresh_station.py saga-main)."""

    @classmethod
    def setUpClass(cls):
        base = os.environ.get("TMPDIR") or os.path.join(REPO, ".tmp")
        os.makedirs(base, exist_ok=True)
        env = mock.patch.dict(os.environ, GALE_STATION_FILES=EXAMPLE)
        env.start()
        cls.addClassCleanup(env.stop)
        config = mock.patch.object(ds, "station_config", return_value=CONFIG)
        config.start()
        cls.addClassCleanup(config.stop)
        cls.tmp = tempfile.mkdtemp(prefix="saga-main.", dir=base)
        cls.addClassCleanup(shutil.rmtree, cls.tmp, True)

        def git(path, *a):
            r = subprocess.run(["git", "-C", path, "-c", "user.name=t", "-c", "user.email=t@t.invalid", *a],
                               capture_output=True, text=True)
            assert r.returncode == 0, r.stderr
            return r.stdout.strip()
        cls.work = os.path.join(cls.tmp, "work")
        cls.saga = os.path.join(cls.tmp, "saga.git")
        os.makedirs(cls.work)
        git(cls.work, "init", "-q", "-b", "main")
        for n in ("a", "b"):
            open(os.path.join(cls.work, n), "w").write(n)
            git(cls.work, "add", n)
            git(cls.work, "commit", "-q", "-m", n)
        cls.merged = git(cls.work, "rev-parse", "HEAD")
        git(cls.work, "checkout", "-q", "-b", "branch")
        open(os.path.join(cls.work, "c"), "w").write("c")
        git(cls.work, "add", "c")
        git(cls.work, "commit", "-q", "-m", "c")
        cls.branch = git(cls.work, "rev-parse", "HEAD")
        subprocess.run(["git", "clone", "-q", "--bare", cls.work, cls.saga], check=True)
        git(cls.saga, "update-ref", "refs/heads/main", cls.merged)  # the branch's commit is in saga, not on main
        # a ssh that records and fails: a deploy that is not refused would reach for it
        cls.bin = os.path.join(cls.tmp, "bin")
        os.makedirs(cls.bin)
        cls.marker = os.path.join(cls.tmp, "ssh-called")
        with open(os.path.join(cls.bin, "ssh"), "w") as fh:
            fh.write(f"#!/bin/sh\necho \"$@\" >> {cls.marker}\nexit 1\n")
        os.chmod(os.path.join(cls.bin, "ssh"), 0o755)

    def env(self):
        return dict(os.environ, GALE_SAGA_REPO=self.saga, PATH=self.bin + os.pathsep + os.environ["PATH"])

    def guard(self, ref, saga=None):
        return fs.saga_main_refusal(self.work, ref, saga or self.saga)

    def test_a_commit_on_saga_main_passes(self):
        self.assertIsNone(self.guard(self.merged))

    def test_a_branch_commit_saga_has_but_main_has_not_refuses(self):
        self.assertIn("is not on saga main", self.guard(self.branch))

    def test_a_commit_saga_does_not_have_refuses(self):
        sha = subprocess.run(["git", "-C", self.work, "-c", "user.name=t", "-c", "user.email=t@t.invalid", "commit-tree",
                              "-m", "x", "HEAD^{tree}", "-p", "HEAD"], capture_output=True, text=True).stdout.strip()
        self.assertIn("is not on saga main", self.guard(sha))

    def test_unreadable_saga_main_refuses(self):
        self.assertIn("cannot be read", self.guard(self.merged, os.path.join(self.tmp, "nowhere.git")))

    def test_the_command_exits_2_and_says_so_for_a_commit_not_on_saga_main(self):
        r = subprocess.run([sys.executable, "-I", os.path.join(REPO, "tools", "fresh_station.py"), "saga-main"],
                           capture_output=True, text=True, env=self.env())   # this checkout's HEAD is not in the fake saga
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("REFUSED", r.stderr)
        self.assertIn("is not on saga main", r.stderr)
        self.assertIn("nothing was changed", r.stderr)

    def test_every_deploy_script_refuses_this_checkout_s_commit_before_reaching_a_host(self):
        # this checkout's HEAD is not in the fake saga at all
        scripts = os.path.join(REPO, "scripts")
        cases = (("deploy_station.sh", "--ssh", "nohost", "--host", "gangleri"),
                 ("deploy_gangleri.sh", "--host", "nohost"),
                 ("deploy_engine.sh", "--host", "nohost"),
                 ("deploy_recorded_decode.sh", "--host", "nohost", "--bin-from", "fixture", "--store", "fixture:radio"))
        for c in cases:
            with self.subTest(script=c[0]):
                if os.path.exists(self.marker):
                    os.remove(self.marker)
                cmd = ["bash", os.path.join(scripts, c[0]), *c[1:]]
                if c[0] == "deploy_gangleri.sh":
                    cmd[1:1] = ["-c", read(os.path.join(EXAMPLE, "scripts", c[0]))]
                r = subprocess.run(cmd, capture_output=True, text=True,
                                   env=self.env(), timeout=120)
                self.assertEqual(r.returncode, 2, r.stderr)
                self.assertIn("is not on saga main", r.stderr)
                self.assertFalse(os.path.exists(self.marker), "a host was reached")

    def test_fresh_refuses_before_anything_is_sent(self):
        old = os.environ.get("GALE_SAGA_REPO")
        os.environ["GALE_SAGA_REPO"] = self.saga
        try:
            out = tempfile.mkdtemp(prefix="fresh.", dir=self.tmp)
            # Exercise the legacy Saga guard. OneStationT2 covers the paired suite guard.
            with mock.patch.object(fs, "suite_checkout", return_value=False):
                rc, log = fs.run("gangleri", "/nowhere", False, repo=REPO, out_dir=out)
            with open(log) as fh:
                txt = fh.read()
        finally:
            if old is None:
                os.environ.pop("GALE_SAGA_REPO")
            else:
                os.environ["GALE_SAGA_REPO"] = old
        self.assertEqual(rc, 2, txt)
        self.assertIn("is not on saga main", txt)
        self.assertIn("nothing was sent or changed", txt)

    def test_a_dry_run_changes_nothing_and_is_not_refused_for_it(self):
        old = os.environ.get("GALE_SAGA_REPO")
        os.environ["GALE_SAGA_REPO"] = self.saga
        try:
            out = tempfile.mkdtemp(prefix="fresh.", dir=self.tmp)
            rc, log = fs.run("gangleri", "/nowhere", True, repo=REPO, out_dir=out)   # refused later: no bare files
            with open(log) as fh:
                txt = fh.read()
        finally:
            if old is None:
                os.environ.pop("GALE_SAGA_REPO")
            else:
                os.environ["GALE_SAGA_REPO"] = old
        self.assertNotIn("is not on saga main", txt)


if __name__ == "__main__":
    unittest.main()
