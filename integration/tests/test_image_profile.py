# SPDX-License-Identifier: GPL-3.0-or-later
"""Inspect the actual factory inputs without downloading, compiling or starting a VM."""
import base64
import configparser
import filecmp
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]


class Screen(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def client_frame(self):
        opcode, size = self.rfile.read(2)
        if not size & 128:
            raise ValueError("missing client mask")
        size &= 127
        if size >= 126:
            size = int.from_bytes(self.rfile.read(2 if size == 126 else 8), "big")
        mask = self.rfile.read(4)
        return opcode, bytes(b ^ mask[i % 4] for i, b in enumerate(self.rfile.read(size)))

    def do_GET(self):
        self.close_connection = True
        if self.path == "/":
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        mode = self.server.modes.pop(0)
        if (mode == "refused" or self.path != "/ws" or self.headers.get("Upgrade") != "websocket"
                or self.headers.get("Connection") != "Upgrade" or self.headers.get("Sec-WebSocket-Version") != "13"):
            self.send_error(400)
            return
        key = self.headers["Sec-WebSocket-Key"]
        digest = hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()
        self.send_response(101)
        self.send_header("Connection", "keep-alive, Upgrade")
        self.send_header("Upgrade", "websocket")
        self.send_header("Sec-WebSocket-Accept", "wrong" if mode == "bad accept" else base64.b64encode(digest).decode())
        self.end_headers()
        if mode == "bad accept":
            return
        opcode, payload = self.client_frame()
        self.server.commands.append((opcode, json.loads(payload)))
        if mode == "timeout":
            self.rfile.read(1)  # Wait for the client's deadline to close the connection.
            return
        if mode == "fragment":
            self.wfile.write(b'\x01\x0b{"ok":true}')
            return
        reply = mode.encode()
        length = bytes([len(reply)]) if len(reply) < 126 else b"\x7e" + len(reply).to_bytes(2, "big")
        self.wfile.write(b"\x81" + length + reply)
        self.server.closes.append(self.client_frame())
        if not self.server.modes:
            self.server.closed.set()


class FactoryProfile(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        # Model a pinned checkout with a downstream sibling, even when the
        # harness puts its temporary directories inside its own worktree.
        self.pin = self.base / "pin"
        for path in ("image", "apps/gale-web/kiosk"):
            shutil.copytree(REPO / path, self.pin / path)
        (self.pin / "scripts").mkdir()
        for name in ("build_image.sh", "install_gale_kiosk.sh", "image_profile.py", "profile_boot_check.py"):
            shutil.copy2(REPO / "scripts" / name, self.pin / "scripts")
        self.profile = self.base / "external profile"
        shutil.copytree(REPO / "tests/fixtures/image-profile", self.profile)
        self.work = self.base / "build area"

    def build(self, *options, error=False):
        before = {p: p.stat().st_mtime_ns for p in self.pin.rglob("*")}
        result = subprocess.run(
            ["bash", self.pin / "scripts/build_image.sh", "--worktree", "--config-only",
             "--work-dir", self.work, *options], cwd=self.base, capture_output=True, text=True)
        self.assertEqual(before, {p: p.stat().st_mtime_ns for p in self.pin.rglob("*")})
        if error:
            self.assertNotEqual(result.returncode, 0)
            return result.stderr
        self.assertEqual(result.returncode, 0, result.stderr)
        plan = Path(result.stdout.strip())
        self.assertEqual(plan.parent, self.work / "tmp")
        for name in ("cloud", "buildvm", "image"):
            self.assertTrue((self.work / name).is_dir())
        self.assertEqual(list((self.work / "cloud").iterdir()), [])
        self.assertEqual(list((self.work / "buildvm").iterdir()), [self.work / "buildvm/lock"])
        return plan

    def test_vm_memory(self):
        for options, expected in [((), "5120"), (("--profile", self.profile), "12288"),
                                  (("--vm-mem", "14336", "--profile", self.profile), "14336"),
                                  (("--vm-mem", "6144"), "6144")]:
            with self.subTest(options=options):
                self.assertEqual((self.build(*options) / "vm-mem").read_text().strip(), expected)

    def test_default(self):
        plan = self.build()
        source = self.pin / "image"
        image = plan / "image"
        files = lambda root: sorted(p.relative_to(root) for p in root.rglob("*") if p.is_file())
        self.assertEqual(files(source), files(image))
        for name in files(source):
            self.assertTrue(filecmp.cmp(source / name, image / name, shallow=False), name)
        self.assertEqual((plan / "targets").read_text().split(), ["ale-scan", "ale-engine"])
        tools = ("gale_term.py gale_ctl.py gale_msg.py lqa_db.py repair_captures.py daylog.py "
                 "ale_health.py gps_pps.py gale_key.py cat_guard.py radio_mode.py services.py "
                 "gale_voice.py sdr_input.py").split()
        self.assertEqual((plan / "install.list").read_text().splitlines(), [
            "755 bld/ale-scan opt/greybeard-ale/bin/ale-scan",
            "755 bld/ale-engine opt/greybeard-ale/bin/ale-engine",
            *[f"644 src/tools/{t} opt/greybeard-ale/tools/{t}" for t in tools],
            "644 src/LICENSE opt/greybeard-ale/LICENSE"])

    def test_verity_slots_fit_full_roots(self):
        def fixed_mib(path):
            conf = configparser.ConfigParser(interpolation=None, strict=False)
            conf.read(path)
            partition = conf["Partition"]
            size = partition["SizeMinBytes"]
            self.assertEqual(size, partition["SizeMaxBytes"])
            self.assertTrue(size.endswith("M"))
            return int(size[:-1])

        # Independent veritysetup measurements from #242, including the superblock.
        for options, root_mib, required_bytes in [
                ((), 1536, 107_375_104),
                (("--profile", self.profile), 3072, 214_749_184)]:
            layout = self.build(*options) / "image/mkosi.repart"
            for root, verity in [("10-root.conf", "11-root-verity.conf"),
                                 ("12-root-b.conf", "13-root-b-verity.conf")]:
                with self.subTest(root_mib=root_mib, slot=root):
                    self.assertEqual(fixed_mib(layout / root), root_mib)
                    self.assertGreaterEqual(fixed_mib(layout / verity) * 1024**2, required_bytes)

    def test_profile(self):
        plan = self.build("--profile", self.profile)
        self.assertEqual((plan / "targets").read_text(), "ale-engine\n")
        self.assertEqual((plan / "install.list").read_text().splitlines(), [
            "755 bld/ale-engine opt/greybeard-ale/bin/ale-engine",
            "644 src/tools/sdr_input.py opt/greybeard-ale/tools/sdr_input.py",
            "644 src/LICENSE opt/greybeard-ale/LICENSE"])
        image = plan / "image"
        extra = image / "mkosi.extra"
        systemd = extra / "usr/lib/systemd"
        conf = (image / "mkosi.conf").read_text().split()
        for package in ("curl", "cage", "polkitd", "libpam-systemd"):
            self.assertIn(package, conf)
        self.assertIn("useradd --system --user-group", (image / "mkosi.postinst").read_text())
        for path in extra.rglob("*"):
            self.assertNotRegex(str(path.relative_to(extra)), r"gale[-_]term|appliance[-.]")
        for path in [image / "mkosi.postinst", *systemd.rglob("*.service"), *systemd.rglob("*.preset")]:
            active = "\n".join(line for line in path.read_text().splitlines() if not line.startswith("#"))
            self.assertNotRegex(active, r"gale[-_]term|appliance-core")
        preset = (systemd / "system-preset/20-screen.preset").read_text()
        for name in ("screen.service", "gale-kiosk.service"):
            self.assertIn("enable " + name, preset)
            self.assertIn("systemctl preset " + name, (image / "mkosi.postinst").read_text())
            self.assertTrue((systemd / "system" / name).is_file())
        self.assertEqual((extra / "opt/screen/status").read_text(), "ok\n")
        check = (systemd / "system/gale-boot-check.service").read_text()
        self.assertIn("After=screen.service gale-kiosk.service", check)
        self.assertIn("gale-boot-check http://127.0.0.1:4101/status screen.service gale-kiosk.service", check)
        self.assertTrue((extra / "opt/greybeard-ale/libexec/gale-boot-check").stat().st_mode & 0o111)
        kiosk = (systemd / "system/gale-kiosk.service").read_text()
        self.assertIn("TTYPath=/dev/tty1", kiosk)
        self.assertIn("GALE_KIOSK_URL=http://127.0.0.1:4101/", kiosk)
        self.assertNotIn("index.html", kiosk)
        self.assertTrue((extra / "etc/pam.d/gale-kiosk").is_file())
        self.assertTrue((extra / "opt/gale/kiosk/gale-kiosk-launch").stat().st_mode & 0o111)

    def test_kiosk_url(self):
        config = self.profile / "profile.json"
        data = json.loads(config.read_text())
        data["kiosk_url"] = "http://127.0.0.1:8200/"
        config.write_text(json.dumps(data))
        extra = self.build("--profile", self.profile) / "image/mkosi.extra"
        for path in ("opt/gale/kiosk/wait.js", "opt/gale/kiosk/wait.html",
                     "etc/chromium/policies/managed/gale-kiosk.json", "usr/lib/systemd/system/gale-kiosk.service"):
            self.assertIn("127.0.0.1:8200", (extra / path).read_text())
            self.assertNotIn("127.0.0.1:4101", (extra / path).read_text())

    def test_refusals(self):
        link = self.base / "alias"
        link.symlink_to(self.pin)
        for option in ("--work-dir", "--vm-dir", "--out"):
            self.assertIn("outside", self.build("--profile", self.profile, option, link / "bad", error=True))
        self.assertIn("excludes", self.build("--profile", self.profile, "--core", ".", error=True))
        config = self.profile / "profile.json"
        config.write_text(config.read_text().replace("sdr_input.py", "../escape.py"))
        self.assertIn("invalid tools", self.build("--profile", self.profile, error=True))

    def test_probe_validation(self):
        path = self.profile / "profile.json"
        config = json.loads(path.read_text())
        http = config.pop("status_url")
        ws = json.loads((self.profile / "ws.json").read_text())["status"]
        for fields, message in [
                ({}, "exactly one"),
                ({"status": ws, "status_url": http}, "exactly one"),
                ({"status_url": ws["ws"]}, "status_url"),
                ({"status": None}, "ws and send"),
                ({"status": {"ws": ws["ws"]}}, "ws and send"),
                ({"status": dict(ws, extra=True)}, "ws and send"),
                ({"status": dict(ws, send='{"cmd":"status"}')}, "JSON object"),
                ({"status": dict(ws, send=[])}, "JSON object"),
                ({"status": dict(ws, send={"value": float("nan")})}, "JSON"),
                *[({"status": dict(ws, ws=url)}, "status.ws") for url in (
                    http, "ws://192.0.2.1:4101/ws", "ws://127.0.0.1/ws", "ws://127.0.0.1:4101",
                    "ws://127.0.0.1:0/ws", "ws://127.0.0.1:65536/ws", "ws://127.0.0.1:4101/ws?x", None)]]:
            with self.subTest(fields=fields):
                path.write_text(json.dumps({**config, **fields}))
                self.assertIn(message, self.build("--profile", self.profile, error=True))
        path.write_text('{"status":{"send":bad}}')
        self.assertIn("Expecting value", self.build("--profile", self.profile, error=True))

    def test_websocket_boot(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), Screen)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        url = f"ws://127.0.0.1:{server.server_port}/ws"
        config = json.loads((self.profile / "ws.json").read_text())
        config["status"]["ws"] = url
        (self.profile / "profile.json").write_text(json.dumps(config))
        extra = self.build("--profile", self.profile) / "image/mkosi.extra"
        service = (extra / "usr/lib/systemd/system/gale-boot-check.service").read_text()
        executable, *args = service.split("ExecStart=")[1].splitlines()[0].split()
        self.assertEqual(args, [url, "screen.service", "gale-kiosk.service"])
        main = runpy.run_path(str(extra / executable.lstrip("/")))["main"]
        active = "ActiveState=active\nSubState=running\nMainPID=42\nNRestarts=0\n"
        good = '{"ok":true,"detail":"' + "a" * 150 + '"}'
        for mode, reason in [(good, "OK"), ('{"ok":false}', "ok: true"), ('{"ok":1}', "ok: true"),
                             ('{}', "ok: true"), ("garbage", "Expecting value"),
                             ("refused", "upgrade refused"), ("bad accept", "upgrade headers"),
                             ("fragment", "unfragmented"), ("timeout", "timed out"),
                             ("unstable", "ok: true")]:
            retry = mode == "unstable"
            server.modes = [good, '{}'] if retry else [mode]
            server.commands, server.closes, server.closed = [], [], threading.Event()
            with self.subTest(mode=mode), patch.dict(os.environ, GALE_BOOT_CHECK_WAIT="1" if retry else "0",
                                                     GALE_BOOT_CHECK_STABLE="1" if retry else "0"), \
                    patch("subprocess.check_output", side_effect=["inactive", "inactive", active, active] * 2), \
                    patch("subprocess.run") as run, patch("builtins.print") as log:
                run.return_value.returncode = 0
                self.assertEqual(main(*args), 0 if mode == good else 1)
                self.assertIn(reason, " ".join(log.call_args.args))
                self.assertEqual(server.modes, [])
                count = 0 if mode in ("refused", "bad accept") else 1 + retry
                if count and mode not in ("timeout", "fragment"):
                    self.assertTrue(server.closed.wait(1))
                    self.assertEqual(server.closes, [(0x88, b"")] * count)
                self.assertEqual(server.commands, [(0x81, {"cmd": "status"})] * count)
                screen = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=2)
                try:
                    screen.request("GET", "/")
                    self.assertEqual(screen.getresponse().status, 200)
                finally:
                    screen.close()

    def test_health_requires_both_units_and_status(self):
        sample = runpy.run_path(str(self.pin / "scripts/profile_boot_check.py"))["sample"]
        active = "ActiveState=active\nSubState=running\nMainPID=42\nNRestarts=0\n"
        with patch("subprocess.check_output") as show, patch("http.client.HTTPConnection") as http, \
                patch("subprocess.run") as browser:
            browser.return_value.returncode = 0
            response = http.return_value.getresponse.return_value
            response.status = 200
            args = ("http://127.0.0.1:4101/status", ["screen.service", "gale-kiosk.service"])
            show.side_effect = ["inactive", "inactive", active, active]
            self.assertEqual(sample(*args), [("42", "0"), ("42", "0")])
            http.return_value.request.assert_called_once_with("GET", "/status")
            show.side_effect = ["inactive", "inactive", active, active.replace("running", "dead")]
            with self.assertRaisesRegex(ValueError, "gale-kiosk"):
                sample(*args)
            show.side_effect = ["inactive", "inactive", active, active]
            browser.return_value.returncode = 1
            with self.assertRaisesRegex(ValueError, "chromium"):
                sample(*args)
            browser.assert_called_with(
                ["pgrep", "-u", "gale-kiosk", "-x", "chromium"],
                stdout=subprocess.DEVNULL)
            browser.return_value.returncode = 0
            show.side_effect = ["inactive", "inactive", active, active]
            response.status = 503
            with self.assertRaisesRegex(ValueError, "503"):
                sample(*args)


if __name__ == "__main__":
    unittest.main()
