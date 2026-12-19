#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""tools/tester_scan.py, deploy/tester-scan/run.sh and deploy/tester-scan/view.py.

  python3 -I tests/test_tester_scan.py [-v]

No station and no real private dir. The page is served in-process on 127.0.0.1 (it listens on 0.0.0.0 on the
station) with an ephemeral port. The station
is a scratch home under this checkout's .t/: a fake ssh runs each remote command there with bash (HOME set to it),
and a fake scp copies into it; a fake crontab keeps the crontab in a file there. run.sh is the real one, started and
stopped by tester_scan's own commands; on PATH, a python3 wrapper stands in for the page (a sleep that holds the
lock, so nothing binds 127.0.0.1:8731 here) and for the station's /healthz read, and the cross-built ale-scan is a
file with an AArch64 header, which fails to run here, so run.sh logs its exit and waits to restart it.
"""
import http.client
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(REPO, "tools"))
sys.path.insert(0, os.path.join(REPO, "deploy", "tester-scan"))
import station_char as sc  # noqa: E402
import tester_scan as ts  # noqa: E402
import view  # noqa: E402

SCRATCH = os.path.join(REPO, ".t")
os.environ[sc.TESTERS_ENV] = os.path.join(SCRATCH, "no-testers-root", "stations")  # never this host's checkout
LABEL = "alpha-test"
ALIAS = "tester-example"
RUN_SH = os.path.join(REPO, "deploy", "tester-scan", "run.sh")

FAKE_SSH = r"""
import json, os, subprocess, sys
argv = sys.argv[1:]
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(json.dumps(["ssh", *argv]) + "\n")
if os.environ.get("FAKE_FAIL") == "unreachable":
    sys.exit(255)
i = 0
while argv[i] == "-o":
    i += 2
if argv[i] != os.environ["FAKE_ALIAS"] or len(argv) != i + 2:
    sys.exit(254)
if argv[i + 1] == "uname -m":
    print(os.environ.get("FAKE_ARCH", "aarch64"))
    sys.exit(0)
sys.exit(subprocess.run(["bash", "-c", argv[i + 1]], cwd=os.environ["FAKE_HOME"],
                        env=dict(os.environ, HOME=os.environ["FAKE_HOME"])).returncode)
"""
FAKE_SCP = r"""
import json, os, shutil, sys
argv = sys.argv[1:]
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(json.dumps(["scp", *argv]) + "\n")
rest, i = [], 0
while i < len(argv):
    if argv[i] == "-o":
        i += 2
        continue
    if argv[i] not in ("-q", "-p"):
        rest.append(argv[i])
    i += 1
alias = os.environ["FAKE_ALIAS"] + ":"
if not rest[-1].startswith(alias) or os.environ.get("FAKE_FAIL") == "copy":
    sys.exit(1)
dst = os.path.join(os.environ["FAKE_HOME"], rest[-1][len(alias):])
for src in rest[:-1]:
    shutil.copy2(src, dst)
"""
FAKE_CRONTAB = """#!/bin/sh
f="$HOME/.fake-crontab"
case "$1" in
-l) [ -f "$f" ] || { echo "no crontab for $(id -un)" >&2; exit 1; }; cat "$f" ;;
-) cat > "$f" ;;
*) exit 2 ;;
esac
"""
# The page and the station's /healthz read; anything else is this host's python.
FAKE_PYTHON3 = """#!/bin/sh
if [ "$1" = -I ] && [ "$2" = view.py ]; then
    : > "$HOME/page-started"
    exec sleep 120
fi
if [ "$1" = -I ] && [ "$2" = -c ]; then
    case "$3" in *127.0.0.1:8731/healthz*)
        [ -n "$FAKE_PAGE_DOWN" ] && exit 1
        echo ok; exit 0 ;;
    esac
fi
exec "%s" "$@"
""" % sys.executable


# The runner as Tyr installed it by hand on the first tester Pi, before this tool.
HAND_RUNNER = '#!/bin/bash\n# Keeps ale-scan scanning HFN on this RTL-SDR and logging, for marscom (Tyr, Alex 2026-12-05).\n# Started by cron @reboot and by hand; one copy only. Restarts the scanner 30 s after it stops.\n# The log is text only (frames and the scanner\'s own lines); at 50 MB it moves to ale-scan.log.1.\ncd "$HOME/ale-scan" || exit 1\nexec 9>run.lock\nflock -n 9 || exit 0\nwhile true; do\n    if [ -f ale-scan.log ] && [ "$(stat -c %s ale-scan.log)" -gt 52428800 ]; then\n        mv -f ale-scan.log ale-scan.log.1\n    fi\n    printf \'%s run.sh: ale-scan starting\\n\' "$(date -u +%FT%TZ)" >> ale-scan.log\n    ./ale-scan --source rtlsdr --plan hfn-rtlsdr >> ale-scan.log 2>&1\n    rc=$?\n    printf \'%s run.sh: ale-scan exited %s; restarting in 30 s\\n\' "$(date -u +%FT%TZ)" "$rc" >> ale-scan.log\n    sleep 30\ndone\n'


def aarch64_elf(path, machine=183):
    head = bytearray(64)
    head[:7] = b"\x7fELF\x02\x01\x01"
    head[18:20] = machine.to_bytes(2, "little")
    with open(path, "wb") as f:
        f.write(bytes(head))
    os.chmod(path, 0o755)


def holders(home):
    """The pids that hold home's ale-scan/run.lock open."""
    lock = os.path.join(home, "ale-scan", "run.lock")
    found = set()
    for pid in filter(str.isdigit, os.listdir("/proc")):
        try:
            fds = os.listdir(f"/proc/{pid}/fd")
        except OSError:
            continue
        for fd in fds:
            try:
                if os.readlink(f"/proc/{pid}/fd/{fd}") == lock:
                    found.add(int(pid))
            except OSError:
                pass
    return found


def read(path):
    with open(path) as f:
        return f.read()


def write(path, text, mode=0o644):
    with open(path, "w") as f:
        f.write(text)
    os.chmod(path, mode)
    return path


# ---------------------------------------------------------------- the page

class Page(unittest.TestCase):
    """view.py served in-process on 127.0.0.1 (0.0.0.0 on the station), an ephemeral port, its log a scratch file."""

    def setUp(self):
        os.makedirs(SCRATCH, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=SCRATCH, prefix="tester-scan-view-")
        self.log = os.path.join(self.tmp.name, "ale-scan.log")
        self.srv = view.make_server(host="127.0.0.1", port=0, log=self.log)
        self.port = self.srv.server_address[1]
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.tmp.cleanup()

    def get(self, path, method="GET", host="127.0.0.1:8731"):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
        c.putheader("Host", host)
        c.endheaders()
        r = c.getresponse()
        body = r.read().decode("utf-8")
        c.close()
        return r.status, r.getheader("Content-Type"), body

    def log_lines(self, *lines, mode="w"):
        with open(self.log, mode) as f:
            f.write("".join(x + "\n" for x in lines))

    def test_listens_on_every_ipv4_address(self):
        self.assertEqual((view.HOST, view.PORT, ts.PORT), ("0.0.0.0", 8731, 8731))
        srv = view.make_server(port=0, log=self.log)
        try:
            self.assertEqual(srv.socket.getsockname()[0], "0.0.0.0")
        finally:
            srv.server_close()
        for other in ("", "localhost", "::", "::1", "192.0.2.5", "127.0.0.2", "100.98.0.1"):
            with self.assertRaises(ValueError, msg=other):
                view.make_server(host=other, port=0, log=self.log)

    def test_clients_on_loopback_and_the_private_lan_only(self):
        for addr in ("127.0.0.1", "127.1.2.3", "10.0.0.1", "10.255.255.254", "172.16.0.1", "172.31.255.254",
                     "192.168.0.1", "192.168.1.50", "169.254.10.20"):
            self.assertTrue(view.client_allowed(addr), addr)
        for addr in ("100.98.0.1", "100.98.0.7", "100.64.0.1", "100.127.255.254", "8.8.8.8", "1.1.1.1",
                     "172.15.255.255", "172.32.0.1", "192.169.0.1", "11.0.0.1", "192.0.2.5", "198.51.100.1",
                     "203.0.113.1", "198.18.0.1", "0.0.0.0", "240.0.0.1", "255.255.255.255", "224.0.0.1",
                     "::1", "fe80::1", "fd00::1", "::ffff:192.168.1.5", "", "localhost", "192.168.1", None):
            self.assertFalse(view.client_allowed(addr), addr)

    def test_a_refused_client_is_dropped_before_its_request(self):
        with unittest.mock.patch.object(view, "client_allowed", return_value=False) as allowed:
            with self.assertRaises((http.client.RemoteDisconnected, ConnectionError)):
                self.get("/healthz")
        allowed.assert_called_with("127.0.0.1")
        self.assertEqual(self.get("/healthz")[0::2], (200, "ok\n"))

    def test_host_rule(self):
        addrs = {"127.0.0.1", "192.168.1.20", "100.98.0.7"}
        for host in ("127.0.0.1:8731", "localhost:8731", "LocalHost:8731", "tester-pi:8731", "TESTER-PI:8731",
                     "tester-pi.local:8731", "Tester-Pi.LOCAL:8731", "192.168.1.20:8731"):
            self.assertTrue(view.host_allowed(host, "Tester-Pi", addrs), host)
        for host in ("evil.example:8731", "EVIL.example:8731", "tester-pi.evil.example:8731",
                     "tester-pi.local.evil:8731", "evil.local:8731", "192.168.1.21:8731", "10.0.0.1:8731",
                     "0.0.0.0:8731", "127.0.0.2:8731",
                     "tester-pi:80", "tester-pi", "127.0.0.1", "localhost", "127.0.0.1:80", "127.0.0.1:08731",
                     "127.0.0.1:8731:8731", ":8731", "[::1]:8731", "192.168.001.20:8731", "", None):
            self.assertFalse(view.host_allowed(host, "Tester-Pi", addrs), host)
        self.assertFalse(view.host_allowed(":8731", "", addrs))
        self.assertFalse(view.host_allowed(".local:8731", "", addrs))
        self.assertTrue(view.host_allowed("localhost:8731", "", set()))

    def test_this_machines_addresses_from_fib_trie(self):
        trie = """Main:
  +-- 0.0.0.0/0 3 0 5
     |-- 0.0.0.0
        /0 universe UNICAST
     +-- 127.0.0.0/8 2 0 2
        +-- 127.0.0.0/31 1 0 0
           |-- 127.0.0.0
              /8 host LOCAL
           |-- 127.0.0.1
              /32 host LOCAL
        |-- 127.255.255.255
           /32 link BROADCAST
     |-- 100.98.0.7
        /32 host LOCAL
     +-- 192.168.1.0/24 2 0 2
        |-- 192.168.1.0
           /24 link UNICAST
        |-- 192.168.1.20
           /32 host LOCAL
        |-- 192.168.1.255
           /32 link BROADCAST
Local:
  +-- 0.0.0.0/0 3 0 5
     |-- 192.168.1.20
        /32 host LOCAL
"""
        self.assertEqual(view.parse_fib_trie(trie), {"127.0.0.1", "100.98.0.7", "192.168.1.20"})
        self.assertEqual(view.local_addresses(os.path.join(self.tmp.name, "none")), set())
        path = os.path.join(self.tmp.name, "fib_trie")
        with open(path, "w") as f:
            f.write(trie)
        self.assertEqual(view.local_addresses(path), {"127.0.0.1", "100.98.0.7", "192.168.1.20"})

    def test_host_read_at_request_time(self):
        self.log_lines("2026-12-05T10:00:00Z run.sh: ale-scan starting")
        with unittest.mock.patch.object(view.socket, "gethostname", return_value="Tester-Pi"), \
                unittest.mock.patch.object(view, "local_addresses", return_value={"127.0.0.1", "192.168.1.20"}):
            for host in ("tester-pi:8731", "tester-pi.local:8731", "192.168.1.20:8731"):
                self.assertEqual(self.get("/", host=host)[0], 200, host)
            self.assertEqual(self.get("/", host="192.168.1.21:8731")[0], 404)
        with unittest.mock.patch.object(view.socket, "gethostname", return_value="other-pi"), \
                unittest.mock.patch.object(view, "local_addresses", return_value={"127.0.0.1", "192.168.1.21"}):
            self.assertEqual(self.get("/", host="192.168.1.20:8731")[0], 404)
            self.assertEqual(self.get("/", host="tester-pi.local:8731")[0], 404)
            self.assertEqual(self.get("/", host="192.168.1.21:8731")[0], 200)
            self.assertEqual(self.get("/", host="other-pi.local:8731")[0], 200)

    def test_takes_no_arguments(self):
        for argv in (["--port", "80"], ["0.0.0.0"], ["8731"]):
            with unittest.mock.patch("sys.stderr"):
                self.assertEqual(view.main(argv), 2)

    def test_only_get_slash_and_healthz(self):
        self.log_lines("2026-12-05T10:00:00Z run.sh: ale-scan starting")
        self.assertEqual(self.get("/healthz")[0::2], (200, "ok\n"))
        status, ctype, body = self.get("/")
        self.assertEqual((status, ctype), (200, "text/html; charset=utf-8"))
        for path in ("/x", "/healthz/", "/?a=1", "/index.html", "/ale-scan.log", "/../ale-scan.log",
                     "//etc/passwd", "/healthz?x", "%2e%2e/ale-scan.log"):
            self.assertEqual(self.get(path)[0], 404, path)
        for method in ("POST", "PUT", "DELETE", "HEAD", "OPTIONS", "PATCH", "TRACE", "BREW"):
            self.assertEqual(self.get("/", method=method)[0], 404, method)

    def test_another_host_header_is_404(self):
        self.log_lines("2026-12-05T10:00:00Z run.sh: ale-scan starting")
        for host in ("evil.example:8731", "rebind.attacker.example:8731", "127.0.0.1", "127.0.0.1:80", "",
                     "localhost"):
            self.assertEqual(self.get("/", host=host)[0], 404, host)
        self.assertEqual(self.get("/", host="localhost:8731")[0], 200)
        self.assertEqual(self.get("/", host=f"{socket.gethostname().upper()}.local:8731")[0], 200)
        for addr in sorted(view.local_addresses()):
            self.assertEqual(self.get("/", host=f"{addr}:8731")[0], 200, addr)

    def test_scanning_and_since_from_the_runners_line(self):
        self.log_lines("2026-12-05T09:00:00Z run.sh: ale-scan starting",
                       "ale-scan: no RTL-SDR found",
                       "2026-12-05T09:00:01Z run.sh: ale-scan exited 1; restarting in 30 s",
                       "2026-12-05T09:00:31Z run.sh: ale-scan starting",
                       '{"utc": "x", "khz": 7102.0, "type": "TIS", "chars": "NOCALL"}')
        body = self.get("/")[2]
        self.assertIn("<h1>Your station is scanning HFN</h1>", body)
        self.assertIn("<p>Since 2026-12-05T09:00:31Z.</p>", body)

    def test_stopped_after_an_exit_or_a_stop(self):
        self.log_lines("2026-12-05T09:00:31Z run.sh: ale-scan starting",
                       "2026-12-05T11:00:00Z run.sh: ale-scan exited 1; restarting in 30 s")
        body = self.get("/")[2]
        self.assertIn("<h1>Your station&#x27;s scanner is stopped</h1>", body)
        self.assertIn("<p>Since 2026-12-05T11:00:00Z.</p>", body)
        self.log_lines("2026-12-05T11:00:30Z run.sh: ale-scan starting", "2026-12-05T12:00:00Z run.sh: stopped",
                       mode="a")
        body = self.get("/")[2]
        self.assertIn("scanner is stopped</h1>", body)
        self.assertIn("<p>Since 2026-12-05T12:00:00Z.</p>", body)

    # Issue #177: the page said "scanning" over a scanner deaf for 7 hours. Alex, 2026-12-08: "it should have failed
    # loudly". A banner at the top, in plain words, with the time it started.
    def stamp(self, ago):
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - ago))

    def minute(self, ago):
        return (f"ale-scan: cat-audio: last 60 s to {self.stamp(ago)[:-1]}.250Z: 110 visits, interval p50 510 ms max "
                "530 ms (Td 500 ms), 0 held past their listen by ALE activity, 0 words")

    def banner(self, body):
        """The banner's text, checked to be the first thing in the body; None when there is none."""
        after = body.split("<body>\n", 1)[1]
        if not after.startswith('<div class="down" role="alert">'):
            self.assertNotIn('class="down"', body)
            return None
        return after.split(">", 1)[1].split("</div>", 1)[0]

    def test_listening_on_cat_audio_has_no_banner(self):
        self.log_lines(f"{self.stamp(300)} run.sh: ale-scan starting", "ale-scan: source cat-audio", self.minute(20))
        body = self.get("/")[2]
        self.assertIsNone(self.banner(body))
        self.assertIn("<h1>Your station is scanning HFN</h1>", body)
        self.log_lines(f"{self.stamp(30)} run.sh: ale-scan starting", "ale-scan: source cat-audio")
        self.assertIsNone(self.banner(self.get("/")[2]), "the first 2 minutes of a run, before its first minute line")

    def test_a_stale_minute_line_is_a_banner(self):
        self.log_lines(f"{self.stamp(25200)} run.sh: ale-scan starting", "ale-scan: source cat-audio",
                       self.minute(25000))
        body = self.get("/")[2]
        self.assertEqual(self.banner(body), "NOT LISTENING: your station is not hearing anything. Ale-scan has written "
                                            "no minute line for 417 minutes: it is not hearing audio. Since "
                                            f"{self.stamp(25000)[:-1]}.250Z.")
        self.assertIn("<h1>Your station&#x27;s scanner is running but not listening</h1>", body)
        self.assertNotIn("scanning HFN", body)

    def test_no_minute_line_two_minutes_into_a_run_is_a_banner(self):
        self.log_lines(f"{self.stamp(180)} run.sh: ale-scan starting", "ale-scan: source cat-audio")
        self.assertIn("no minute line since it started 3 minutes ago", self.banner(self.get("/")[2]))

    def test_the_audio_dying_ale_scan_exiting_and_restarting_are_banners(self):
        err = (f"ERROR {self.stamp(100)[:-1]}.500Z ale-scan: cat-audio: the audio stopped: arecord exited 1 (its own "
               "message, if any, is above); exiting 1 to be started again")
        self.log_lines(f"{self.stamp(400)} run.sh: ale-scan starting", "ale-scan: source cat-audio", self.minute(110),
                       "arecord: main:850: audio open error: Device or resource busy", err)
        b = self.banner(self.get("/")[2])
        self.assertTrue(b.startswith("NOT LISTENING: your station is not hearing anything. Cat-audio: the audio "
                                     "stopped: arecord exited 1"), b)
        self.assertTrue(b.endswith(f"; ale-scan is exiting. Since {self.stamp(100)[:-1]}.500Z."), b)
        self.log_lines(f"{self.stamp(99)} run.sh: ale-scan exited 1; restarting in 30 s", mode="a")
        b = self.banner(self.get("/")[2])
        self.assertIn("Ale-scan exited 1 (cat-audio: the audio stopped: arecord exited 1", b)
        self.assertIn("run.sh starts it again 30 s after each exit", b)
        self.assertTrue(b.endswith(f"Since {self.stamp(100)[:-1]}.500Z."), "since the audio stopped: " + b)
        # Busy every time: each run fails at once. The banner stays through the restarts, from the first failure.
        self.log_lines(f"{self.stamp(69)} run.sh: ale-scan starting", "ale-scan: source cat-audio", mode="a")
        b = self.banner(self.get("/")[2])
        self.assertIn("Ale-scan is starting again after a failure and has not yet been heard listening", b)
        self.assertTrue(b.endswith(f"Since {self.stamp(100)[:-1]}.500Z."), b)
        self.log_lines(self.minute(1), mode="a")
        self.assertIsNone(self.banner(self.get("/")[2]), "heard again: no banner")

    def test_stopped_and_never_started_are_banners(self):
        self.assertEqual(self.banner(self.get("/")[2]), "NOT LISTENING: your station is not hearing anything. The "
                                                        "scanner has not been started: run.sh has written no line.")
        self.log_lines("2026-12-05T12:00:00Z run.sh: stopped")
        self.assertEqual(self.banner(self.get("/")[2]), "NOT LISTENING: your station is not hearing anything. The "
                                                        "scanner is stopped. Since 2026-12-05T12:00:00Z.")

    def test_the_banner_is_escaped_and_plain(self):
        self.log_lines(f"{self.stamp(60)} run.sh: ale-scan starting",
                       f"ERROR {self.stamp(50)} ale-scan: cat-audio: <b>x</b>\x07; exiting 1 to be started again")
        b = self.banner(self.get("/")[2])
        self.assertIn("&lt;b&gt;x&lt;/b&gt;?", b)

    def test_listening_line_is_what_status_prints(self):
        self.log_lines(f"{self.stamp(300)} run.sh: ale-scan starting", "ale-scan: source cat-audio", self.minute(20),
                       '{"type": "TIS", "chars": "NOCALL"}')
        self.assertEqual(view.listening_line(self.log), "yes")
        self.assertEqual(view.listening_line(self.log, now=time.time() + 600),
                         f"no: ale-scan has written no minute line for 10 minutes: it is not hearing audio, since "
                         f"{self.stamp(20)[:-1]}.250Z")
        self.log_lines(f"{self.stamp(300)} run.sh: ale-scan starting", "ale-scan: source rtlsdr")
        self.assertEqual(view.listening_line(self.log, now=time.time() + 6000), "yes", "an SDR has no minute line")

    def test_no_log_is_stopped(self):
        status, _, body = self.get("/")
        self.assertEqual(status, 200)
        self.assertIn("scanner is stopped</h1>", body)
        self.assertNotIn("Since", body)
        self.assertIn("<p>No log yet.</p>", body)
        self.assertIn("<p>No WWV clock line yet.</p>", body)

    def test_a_partial_line_waits_and_a_new_log_is_read_from_its_start(self):
        with open(self.log, "w") as f:
            f.write("2026-12-05T09:00:00Z run.sh: ale-scan starting\n2026-12-05T09:05:00Z run.sh: ale-scan exi")
        self.assertIn("scanning HFN</h1>", self.get("/")[2])
        with open(self.log, "a") as f:
            f.write("ted 0; restarting in 30 s\n")
        self.assertIn("scanner is stopped</h1>", self.get("/")[2])
        # run.sh moves the log aside at a restart: a new file
        os.rename(self.log, self.log + ".1")
        self.log_lines("2026-12-05T09:05:30Z run.sh: ale-scan starting")
        body = self.get("/")[2]
        self.assertIn("scanning HFN</h1>", body)
        self.assertIn("Since 2026-12-05T09:05:30Z.", body)

    def test_escapes_html(self):
        self.log_lines("2026-12-05T09:00:00Z run.sh: ale-scan starting",
                       '<script>alert("x")</script> & <b>bold</b>',
                       "ale-scan: WWV CONFIRMED: clock offset +0.400 ms, sigma 1.0 ms <img src=x onerror=y>")
        body = self.get("/")[2]
        self.assertNotIn("<script", body)
        self.assertNotIn("<b>", body)
        self.assertNotIn("<img", body)
        self.assertIn("&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt; &amp; &lt;b&gt;bold&lt;/b&gt;", body)
        self.assertIn("<p>ale-scan: WWV CONFIRMED: clock offset +0.400 ms, sigma 1.0 ms &lt;img src=x onerror=y&gt;</p>",
                      body)

    def test_the_newest_wwv_line_and_not_a_words_clock_field(self):
        self.log_lines("2026-12-05T09:00:00Z run.sh: ale-scan starting",
                       "ale-scan: plan has a wwv block but no --wwv-live: skipping clock sync",
                       "ale-scan: WWV band scan, C/N0 dB-Hz: 5.0 MHz 41 10.0 MHz 48",
                       '{"utc": "x", "khz": 7102.0, "type": "TIS", "chars": "NOCALL", "clock": "wwv"}',
                       "ale-scan: rtlsdr: direct sampling 2, gain 0.0 dB")
        body = self.get("/")[2]
        self.assertIn("<h2>WWV clock</h2>\n<p>ale-scan: WWV band scan, C/N0 dB-Hz: 5.0 MHz 41 10.0 MHz 48</p>", body)

    def test_the_last_40_lines(self):
        self.log_lines("2026-12-05T09:00:00Z run.sh: ale-scan starting", *("line %03d" % i for i in range(500)))
        body = self.get("/")[2]
        pre = re.search(r"<pre>(.*)</pre>", body, re.S).group(1).split("\n")
        self.assertEqual(pre, ["line %03d" % i for i in range(460, 500)])
        self.assertIn("<h2>Scanner log, this run, last 40 lines</h2>", body)

    def test_only_the_current_run_s_lines(self):
        """Issue #176: the RTL-SDR's errors from before the switch to the radio showed as current."""
        self.log_lines("2026-12-08T09:00:00Z run.sh: receiver RTL-SDR",
                       "2026-12-08T09:00:00Z run.sh: ale-scan starting",
                       "ale-scan: no RTL-SDR found",
                       "2026-12-08T09:00:01Z run.sh: ale-scan exited 1; restarting in 30 s",
                       "2026-12-08T09:00:31Z run.sh: receiver Icom IC-PCR2500",
                       "2026-12-08T09:00:31Z run.sh: ale-scan starting",
                       "ale-scan: source cat-audio")
        pre = re.search(r"<pre>(.*)</pre>", self.get("/")[2], re.S).group(1).split("\n")
        self.assertEqual(pre, ["2026-12-08T09:00:31Z run.sh: receiver Icom IC-PCR2500",
                               "2026-12-08T09:00:31Z run.sh: ale-scan starting", "ale-scan: source cat-audio"])
        self.log_lines("2026-12-08T09:05:00Z run.sh: ale-scan exited 1; restarting in 30 s", mode="a")
        pre = re.search(r"<pre>(.*)</pre>", self.get("/")[2], re.S).group(1).split("\n")
        self.assertEqual(pre[0], "2026-12-08T09:00:31Z run.sh: receiver Icom IC-PCR2500", "an exit is its run's last line")
        self.assertEqual(view.this_run(["a", "b"]), ["a", "b"], "a start further back: every line is the run's")
        self.assertEqual(view.this_run(["x", "T run.sh: ale-scan starting", "y"]), ["T run.sh: ale-scan starting", "y"])

    def test_plain_page_with_a_refresh_and_nothing_else(self):
        self.log_lines("2026-12-05T09:00:00Z run.sh: ale-scan starting")
        body = self.get("/")[2]
        self.assertIn('<meta http-equiv="refresh" content="10">', body)
        self.assertIn("<title>MARSCOM: your station</title>", body)
        for bad in ("<script", "<form", "<input", "<button", "<link", "<iframe", "src=", "href=", "http://",
                    "https://", "javascript"):
            self.assertNotIn(bad, body.lower())

    def test_names_the_receiver_from_receiver_conf_only(self):
        self.log_lines("2026-12-05T09:00:00Z run.sh: ale-scan starting")
        self.assertIn("<p>Receiver: RTL-SDR.</p>", self.get("/")[2])  # no receiver.conf: run.sh's RTL-SDR
        conf = os.path.join(self.tmp.name, "receiver.conf")
        write(conf, "source cat-audio\nname Icom IC-PCR2500\nplan hfn-pcr\ndata_file pcr2500.json\n"
                    "cat_port /dev/serial/by-id/usb-private-port\naudio_device plughw:CARD=Private,DEV=0\n", 0o600)
        body = self.get("/")[2]
        self.assertIn("<p>Receiver: Icom IC-PCR2500.</p>", body)
        for private in ("private", "Private", "/dev/", "plughw"):
            self.assertNotIn(private, body)
        write(conf, "source cat-audio\nname <b>x</b>\n", 0o600)
        self.assertIn("<p>Receiver: not named.</p>", self.get("/")[2])
        self.assertEqual(view.receiver_name(os.path.join(self.tmp.name, "none")), "RTL-SDR")

    # Alex, 2026-12-08: the station's logs and its local page say CUI when its plan carries a .qrg's scan groups.
    MARKED_CONF = ("# CUI\nsource cat-audio\nname Icom IC-PCR2500\nplan hfn-pcr\n"
                   "plan_sets 9 HFN + 6 TAS NVIS SOUTH = 15 channels, 2 ch/s\ndata_file pcr2500.json\n"
                   "cat_port /dev/serial/by-id/usb-private-port\naudio_device plughw:CARD=Private,DEV=0\nmarking CUI\n")
    CUI_DIV = '<div class="cui">CUI</div>'

    def test_a_marked_station_shows_cui_at_the_top_and_the_bottom(self):
        self.log_lines(f"{self.stamp(30)} run.sh: ale-scan starting", "ale-scan: source cat-audio")
        write(os.path.join(self.tmp.name, "receiver.conf"), self.MARKED_CONF, 0o600)
        body = self.get("/")[2]
        self.assertTrue(body.split("<body>\n", 1)[1].startswith(self.CUI_DIV + "\n"), "the very top")
        self.assertTrue(body.endswith(self.CUI_DIV + "\n</body>\n</html>\n"), "the very bottom")
        self.assertEqual(body.count(">CUI<"), 2)
        self.assertIn(".cui{text-align:center;font-weight:bold;", body)  # centred, bold, "CUI" on its own
        self.assertIn("<h1>Your station is scanning HFN and TAS NVIS SOUTH</h1>", body)
        for private in ("private", "Private", "/dev/", "plughw"):
            self.assertNotIn(private, body)
        self.log_lines(f"{self.stamp(30)} run.sh: stopped")  # the NOT LISTENING banner sits under the marking
        body = self.get("/")[2]
        after = body.split("<body>\n", 1)[1]
        self.assertTrue(after.startswith(self.CUI_DIV + '\n<div class="down" role="alert">'), after[:120])
        self.assertTrue(body.endswith(self.CUI_DIV + "\n</body>\n</html>\n"))

    def test_no_marking_without_the_marking_line(self):
        self.log_lines(f"{self.stamp(30)} run.sh: ale-scan starting")
        conf = os.path.join(self.tmp.name, "receiver.conf")
        for text in (None,  # no receiver.conf: the RTL-SDR on HFN
                     "source rtlsdr\nname RTL-SDR\nplan hfn-rtlsdr\nplan_sets 9 HFN = 9 channels, 2 ch/s\n",
                     self.MARKED_CONF.replace("marking CUI\n", ""),
                     self.MARKED_CONF.replace("marking CUI\n", "marking cui\nmarking CUI x\n# marking CUI\n")):
            if text is not None:
                write(conf, text, 0o600)
            body = self.get("/")[2]
            self.assertNotIn("CUI", body, text)
            self.assertNotIn('class="cui"', body.split("</style>", 1)[1], text)

    def test_the_heading_names_the_plans_sets(self):
        self.log_lines(f"{self.stamp(30)} run.sh: ale-scan starting")
        conf = os.path.join(self.tmp.name, "receiver.conf")
        self.assertIn("<h1>Your station is scanning HFN</h1>", self.get("/")[2], "no receiver.conf: hfn-rtlsdr")
        for sets, said in (("9 HFN = 9 channels, 2 ch/s", "HFN"),
                           ("9 HFN + 6 TAS NVIS SOUTH = 15 channels, 2 ch/s", "HFN and TAS NVIS SOUTH"),
                           ("9 HFN + 5 TEST NVIS + 2 TEST DAY = 16 channels, 2 ch/s", "HFN, TEST NVIS and TEST DAY")):
            write(conf, f"source rtlsdr\nname RTL-SDR\nplan x\nplan_sets {sets}\n", 0o600)
            self.assertIn(f"<h1>Your station is scanning {said}</h1>", self.get("/")[2], sets)
        for bad in ("source rtlsdr\nname RTL-SDR\nplan x\n",  # an install made before plan_sets
                    "plan_sets 9 HFN <b> = 9 channels, 2 ch/s\n", "plan_sets 9 HFN + = 9 channels, 2 ch/s\n",
                    "plan_sets HFN = 9 channels, 2 ch/s\n"):
            write(conf, bad, 0o600)
            body = self.get("/")[2]
            self.assertIn("<h1>Your station is scanning</h1>", body, bad)
            self.assertNotIn("&lt;b&gt;", body)
        self.assertEqual(view.said_sets(["HFN"]), "HFN")
        self.assertEqual(view.plan_labels(os.path.join(self.tmp.name, "none")), ["HFN"])

    def test_tail_reads_from_the_end(self):
        self.log_lines(*("x" * 100 for _ in range(50000)))
        self.assertEqual(view.tail(self.log), ["x" * 100] * 40)
        self.assertEqual(view.tail(os.path.join(self.tmp.name, "none")), [])


# ---------------------------------------------------------------- the tool, against a fake station

class Station(unittest.TestCase):
    """tester_scan against a scratch station home, with ssh, scp, crontab and python3 faked on PATH."""

    def setUp(self):
        os.makedirs(SCRATCH, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=SCRATCH, prefix="tester-scan-")
        self.root = os.path.join(self.tmp.name, "stations")
        self.home = os.path.join(self.tmp.name, "station-home")
        self.bin = os.path.join(self.tmp.name, "bin")
        self.pi = os.path.join(self.tmp.name, "pi-scan")
        for d in (self.home, self.bin, self.pi):
            os.makedirs(d)
        for name, body in (("ssh", FAKE_SSH), ("scp", FAKE_SCP)):
            write(os.path.join(self.bin, name), f"#!{sys.executable} -I\n{body}", 0o755)
        write(os.path.join(self.bin, "crontab"), FAKE_CRONTAB, 0o755)
        write(os.path.join(self.bin, "python3"), FAKE_PYTHON3, 0o755)
        aarch64_elf(os.path.join(self.pi, "ale-scan"))
        self.log = os.path.join(self.tmp.name, "calls.log")
        self.env = {"PATH": self.bin + os.pathsep + os.environ.get("PATH", ""), "FAKE_LOG": self.log,
                    "FAKE_HOME": self.home, "FAKE_ALIAS": ALIAS, "GALE_PI_OUT": self.pi,
                    "TMPDIR": self.tmp.name}
        quiet = lambda _: None  # noqa: E731
        sc.cmd_new(self.root, LABEL, out=quiet)
        sc.cmd_set(self.root, LABEL, "receiver.kind", "rtl-sdr", out=quiet)
        sc.cmd_set(self.root, LABEL, "access.ssh_host", ALIAS, out=quiet)

    def tearDown(self):
        subprocess.run(["bash", "-c", ts.STOP], env=dict(os.environ, **self.env, HOME=self.home),
                       capture_output=True, timeout=60)
        self.tmp.cleanup()

    def tool(self, *argv, **env):
        lines = []
        with unittest.mock.patch.dict(os.environ, {**self.env, **env}):
            rc = ts.main(["--private-root", self.root, *argv], out=lines.append)
        return rc, lines

    def calls(self):
        return [json.loads(x) for x in read(self.log).splitlines()] if os.path.exists(self.log) else []

    def crontab(self):
        p = os.path.join(self.home, ".fake-crontab")
        return read(p) if os.path.exists(p) else None

    def wait_for(self, pred, what, timeout=15):
        end = time.time() + timeout
        while time.time() < end:
            if pred():
                return
            time.sleep(0.1)
        self.fail(what)

    def scan_log(self):
        p = os.path.join(self.home, "ale-scan", "ale-scan.log")
        return read(p) if os.path.exists(p) else ""

    SSH = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=30"]

    def test_finds_a_tester_station_in_the_testers_root(self):
        os.makedirs(os.path.join(self.tmp.name, "checkout"))
        troot = os.path.join(self.tmp.name, "checkout", "stations")
        quiet = lambda _: None  # noqa: E731
        for argv in (["new", "tester-one", "--tester"], ["set", "tester-one", "receiver.kind", "rtl-sdr"],
                     ["set", "tester-one", "access.ssh_host", ALIAS]):
            self.assertEqual(sc.main(["--testers-root", troot, *argv], out=quiet), 0, argv)
        self.assertTrue(os.path.isfile(os.path.join(troot, "tester-one", "profile.json")))

        def status(argv, **env):
            lines = []
            with unittest.mock.patch.dict(os.environ, {**self.env, **env}):
                rc = ts.main(argv, out=lines.append)
            return rc, lines

        self.assertEqual(status(["--testers-root", troot, "status", "tester-one"]),
                         (0, ["tester-one: installed no"]))
        self.assertEqual(status(["status", "tester-one"], **{sc.TESTERS_ENV: troot}),
                         (0, ["tester-one: installed no"]))
        rc, lines = status(["status", "tester-one"])  # the module's scratch testers root does not hold it
        self.assertEqual(rc, 2)
        self.assertIn("no instance tester-one", lines[-1])
        rc, lines = status(["--private-root", self.root, "--testers-root", troot, "status", "tester-one"])
        self.assertEqual(rc, 2)  # an explicit --private-root wins
        self.assertEqual(status(["--private-root", self.root, "--testers-root", troot, "status", LABEL]),
                         (0, [f"{LABEL}: installed no"]))

    def test_install_on_x86_copies_the_matching_binary(self):
        x86 = os.path.join(self.tmp.name, "x86")
        os.mkdir(x86)
        aarch64_elf(os.path.join(x86, "ale-scan"), machine=62)
        rc, lines = self.tool("install", LABEL, FAKE_ARCH="x86_64", GALE_X86_OUT=x86)
        self.assertEqual(rc, 0, lines)
        copied = [call for call in self.calls() if call[0] == "scp"][0]
        self.assertIn(os.path.join(x86, "ale-scan"), copied)
        self.assertNotIn(os.path.join(self.pi, "ale-scan"), copied)

    def test_install_refuses_arm_binary_for_x86_before_stopping(self):
        rc, lines = self.tool("install", LABEL, FAKE_ARCH="x86_64", GALE_X86_OUT=self.pi)
        self.assertEqual(rc, 2)
        self.assertIn("is not an x86-64 ELF", lines[-1])
        self.assertEqual(self.calls(), [self.SSH + [ALIAS, sc.SCAN_ARCH_PROBE]])

    def test_install_runs_these_steps_with_the_host_literal(self):
        rc, lines = self.tool("install", LABEL)
        self.assertEqual(rc, 0, lines)
        calls = self.calls()
        self.assertEqual(calls, [
            self.SSH + [ALIAS, sc.SCAN_ARCH_PROBE],
            self.SSH + [ALIAS, ts.STOP],
            self.SSH + [ALIAS, ts.PREP],
            ["scp", "-q", "-p", *self.SSH[1:], os.path.join(self.pi, "ale-scan"),
             os.path.join(REPO, "plans", "amateur", "hfn-rtlsdr"), RUN_SH,
             ts.LOG_WRITER, os.path.join(REPO, "deploy", "tester-scan", "view.py"), f"{ALIAS}:ale-scan/"],
            self.SSH + [ALIAS, ts.put_cmd("receiver.conf")],
            self.SSH + [ALIAS, ts.CRON],
            self.SSH + [ALIAS, ts.START],
        ])
        for c in calls:
            self.assertEqual(sum(a == ALIAS or a.startswith(ALIAS + ":") for a in c), 1, c)
            self.assertFalse([a for a in c[-1:] if ALIAS in a and c[0] == "ssh"], c)  # not inside a remote command
        self.assertEqual(lines, [f"{LABEL}: not installed",
                                 f"{LABEL}: copied ale-scan, hfn-rtlsdr, run.sh, rotate_log.py and view.py to ~/ale-scan",
                                 f"{LABEL}: wrote receiver.conf; receiver RTL-SDR; plan hfn-rtlsdr: 9 HFN = 9 channels, "
                                 "2 ch/s (the RTL-SDR's plan)",
                                 f"{LABEL}: crontab @reboot line set",
                                 f"{LABEL}: started; the page is http://<the station's LAN address>:8731/ or "
                                 "http://<hostname>.local:8731/ from the tester's home network, "
                                 "http://127.0.0.1:8731/ on the station"])
        d = os.path.join(self.home, "ale-scan")
        self.assertEqual(sorted(x for x in os.listdir(d) if not x.endswith((".log", ".lock"))),
                         ["ale-scan", "hfn-rtlsdr", "receiver.conf", "rotate_log.py", "run.sh", "view.py"])
        self.assertEqual(read(os.path.join(d, "receiver.conf")),
                         "source rtlsdr\nname RTL-SDR\nplan hfn-rtlsdr\nplan_sets 9 HFN = 9 channels, 2 ch/s\n")
        self.assertEqual(os.stat(os.path.join(d, "receiver.conf")).st_mode & 0o777, 0o600)
        for x in ("run.sh", "ale-scan"):
            self.assertTrue(os.access(os.path.join(d, x), os.X_OK), x)
        self.assertEqual(self.crontab(), ts.CRON_LINE + "\n")
        self.assertEqual(ts.CRON_LINE, "@reboot $HOME/ale-scan/run.sh >/dev/null 2>&1")
        self.assertTrue(holders(self.home))
        self.wait_for(lambda: os.path.exists(os.path.join(self.home, "page-started")), "the page was not started")
        self.wait_for(lambda: "run.sh: ale-scan starting" in self.scan_log(), "run.sh logged no start")
        self.assertRegex(self.scan_log(), r"(?m)^\S+Z run\.sh: receiver RTL-SDR\n\S+Z run\.sh: ale-scan starting$")

    def test_install_again_stops_the_running_scanner_and_keeps_the_crontab(self):
        self.assertEqual(self.tool("install", LABEL)[0], 0)
        before = holders(self.home)
        self.assertTrue(before)
        rc, lines = self.tool("install", LABEL)
        self.assertEqual(rc, 0, lines)
        self.assertEqual(lines[0], f"{LABEL}: stopped the running scanner")
        self.assertEqual(lines[3], f"{LABEL}: crontab @reboot line kept")
        self.assertEqual(self.crontab(), ts.CRON_LINE + "\n")
        after = holders(self.home)
        self.assertTrue(after)
        self.assertFalse(before & after)
        self.assertIn("run.sh: stopped", self.scan_log())

    def test_crontab_keeps_other_lines_and_replaces_an_older_runner_line(self):
        os.makedirs(os.path.join(self.home, "ale-scan"))
        other = "MAILTO=\"\"\n0 * * * * echo hourly\n"
        write(os.path.join(self.home, ".fake-crontab"), other + "@reboot /home/marscom/ale-scan/run.sh\n")
        self.assertEqual(self.tool("install", LABEL)[0], 0)
        self.assertEqual(self.crontab(), other + ts.CRON_LINE + "\n")
        rc, lines = self.tool("install", LABEL)
        self.assertEqual(lines[3], f"{LABEL}: crontab @reboot line kept")
        self.assertEqual(self.crontab(), other + ts.CRON_LINE + "\n")
        # the line twice is put right to once
        write(os.path.join(self.home, ".fake-crontab"), other + ts.CRON_LINE + "\n" + ts.CRON_LINE + "\n")
        rc, lines = self.tool("install", LABEL)
        self.assertEqual(lines[3], f"{LABEL}: crontab @reboot line set")
        self.assertEqual(self.crontab(), other + ts.CRON_LINE + "\n")

    def test_stop_ends_runner_page_and_scanner_and_start_brings_them_back(self):
        self.assertEqual(self.tool("install", LABEL)[0], 0)
        self.wait_for(lambda: os.path.exists(os.path.join(self.home, "page-started")), "the page was not started")
        self.assertEqual(self.tool("stop", LABEL), (0, [f"{LABEL}: stopped"]))
        self.assertEqual(holders(self.home), set())
        self.assertRegex(self.scan_log().splitlines()[-1], r"^\S+Z run\.sh: stopped$")
        self.assertEqual(self.tool("stop", LABEL), (0, [f"{LABEL}: not running"]))
        os.unlink(os.path.join(self.home, "page-started"))
        self.assertEqual(self.tool("start", LABEL), (0, [f"{LABEL}: started"]))
        self.assertEqual(self.tool("start", LABEL), (0, [f"{LABEL}: already running"]))
        self.wait_for(lambda: os.path.exists(os.path.join(self.home, "page-started")), "the page was not restarted")

    def test_stop_ends_a_runner_started_by_hand_too(self):
        """The runner Tyr installed by hand before this tool: no process group of its own, found by the lock."""
        self.assertEqual(self.tool("install", LABEL)[0], 0)
        self.assertEqual(self.tool("stop", LABEL)[0], 0)
        d = os.path.join(self.home, "ale-scan")
        write(os.path.join(d, "run.sh"), HAND_RUNNER, 0o755)
        p = subprocess.Popen(["bash", "-c", "./run.sh"], cwd=d, env=dict(os.environ, **self.env, HOME=self.home),
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.wait_for(lambda: holders(self.home), "the old runner did not take its lock")
        self.assertEqual(self.tool("stop", LABEL), (0, [f"{LABEL}: stopped"]))
        self.assertEqual(holders(self.home), set())
        p.wait(timeout=10)

    def test_status_prints_no_log_line(self):
        self.assertEqual(self.tool("status", LABEL), (0, [f"{LABEL}: installed no"]))
        self.assertEqual(self.tool("install", LABEL)[0], 0)
        with open(os.path.join(self.home, "ale-scan", "ale-scan.log"), "a") as f:
            f.write('{"type": "TIS", "chars": "NOCALL"}\n')
        size = os.path.getsize(os.path.join(self.home, "ale-scan", "ale-scan.log"))
        self.wait_for(lambda: "ale-scan exited" in self.scan_log(), "run.sh logged no exit")
        rc, lines = self.tool("status", LABEL)
        self.assertEqual(rc, 3, "the AArch64 stand-in cannot run here: the scanner is not listening")
        self.assertEqual(lines[:2], [f"{LABEL}: installed yes", f"{LABEL}: running yes"])
        self.assertRegex(lines[2], rf"^{LABEL}: scanner (yes|no)$")
        self.assertRegex(lines[3], rf"^{LABEL}: listening no: ale-scan exited \d+; run\.sh starts it again 30 s after "
                                   r"each exit, since \S+Z$")
        self.assertEqual(lines[4], f"{LABEL}: receiver RTL-SDR")
        self.assertEqual(lines[5], f"{LABEL}: plan 9 HFN = 9 channels, 2 ch/s")
        self.assertRegex(lines[6], rf"^{LABEL}: log \d+ bytes$")
        self.assertGreaterEqual(int(lines[6].split()[2]), size)
        self.assertEqual(lines[7], f"{LABEL}: page /healthz ok")
        self.assertEqual(len(lines), 8, "an unmarked station prints no marking line")
        self.assertNotIn("NOCALL", "\n".join(lines))
        self.assertEqual(self.tool("status", LABEL, FAKE_PAGE_DOWN="1")[1][7], f"{LABEL}: page /healthz unreachable")
        conf = os.path.join(self.home, "ale-scan", "receiver.conf")
        write(conf, "source rtlsdr\nname RTL-SDR\nplan hfn-rtlsdr\n", 0o600)  # an install made before plan_sets
        self.assertEqual(self.tool("status", LABEL)[1][5], f"{LABEL}: plan unknown")
        write(conf, "source rtlsdr\nname RTL-SDR\nplan hfn-rtlsdr\nplan_sets 9 HFN; $(id) <b>\n", 0o600)
        self.assertEqual(self.tool("status", LABEL)[1][5], f"{LABEL}: plan unknown")
        self.tool("stop", LABEL)
        rc, lines = self.tool("status", LABEL)
        self.assertEqual((rc, lines[1]), (3, f"{LABEL}: running no"))
        self.assertRegex(lines[3], rf"^{LABEL}: listening no: the scanner is stopped, since \S+Z$")

    def test_status_says_listening_from_the_log_and_exits_3_when_deaf(self):
        """Issue #177: a cat-audio scanner deaf for 7 hours showed "scanner yes". The log is written here as each
        case leaves it; the runner is stopped, so status reads only the log."""
        self.assertEqual(self.tool("install", LABEL)[0], 0)
        self.tool("stop", LABEL)
        log = os.path.join(self.home, "ale-scan", "ale-scan.log")
        now = time.time()
        t = lambda ago: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - ago))  # noqa: E731
        head = [f"{t(600)} run.sh: receiver Icom IC-PCR2500", f"{t(600)} run.sh: ale-scan starting",
                "ale-scan: source cat-audio", '{"type": "TIS", "chars": "NOCALL"}']
        minute = lambda ago: f"ale-scan: cat-audio: last 60 s to {t(ago)[:-1]}.000Z: 110 visits, interval p50 510 ms " \
                             "max 530 ms (Td 500 ms), 0 held past their listen by ALE activity, 0 words"  # noqa: E731
        for body, rc, said in (
                ([minute(30)], 0, "yes"),
                ([minute(400)], 3, rf"no: ale-scan has written no minute line for 7 minutes: it is not hearing audio, "
                                   rf"since {re.escape(t(400)[:-1])}\.000Z"),
                ([], 3, rf"no: ale-scan has written no minute line since it started 10 minutes ago: it is not hearing "
                        rf"audio, since {re.escape(t(600))}"),
                ([minute(200), f"ERROR {t(190)[:-1]}.120Z ale-scan: cat-audio: the audio stopped: arecord exited 1 (its own "
                  "message, if any, is above); exiting 1 to be started again",
                  f"{t(189)} run.sh: ale-scan exited 1; restarting in 30 s"], 3,
                 rf"no: ale-scan exited 1 \(cat-audio: the audio stopped: arecord exited 1 \(its own message, if any, "
                 rf"is above\)\); run\.sh starts it again 30 s after each exit, since {re.escape(t(190)[:-1])}\.120Z")):
            write(log, "\n".join(head + body) + "\n")
            rc_got, lines = self.tool("status", LABEL)
            self.assertEqual(rc_got, rc, lines)
            self.assertRegex(lines[3], rf"^{LABEL}: listening {said}$")
            self.assertNotIn("NOCALL", "\n".join(lines))

    def test_refusals_before_any_remote_change(self):
        os.unlink(os.path.join(self.pi, "ale-scan"))
        rc, lines = self.tool("install", LABEL)
        self.assertEqual(rc, 2)
        self.assertIn("build it with tools/build_pi_scan.sh", lines[0])
        shutil.copy("/bin/true", os.path.join(self.pi, "ale-scan"))
        self.assertIn("is not an AArch64 ELF", self.tool("install", LABEL)[1][0])
        quiet = lambda _: None  # noqa: E731
        aarch64_elf(os.path.join(self.pi, "ale-scan"))
        sc.cmd_set(self.root, LABEL, "receiver.kind", "rsp2", out=quiet)
        self.assertIn("neither icom-pcr nor rtl-sdr", self.tool("install", LABEL)[1][0])
        sc.cmd_set(self.root, LABEL, "receiver.kind", "rtl-sdr", out=quiet)
        sc.cmd_set(self.root, LABEL, "access.ssh_host", "unknown", out=quiet)
        for cmd in ("install", "status", "stop", "start"):
            rc, lines = self.tool(cmd, LABEL)
            self.assertEqual(rc, 2)
            self.assertIn("access.ssh_host is unknown", lines[0])
        self.assertEqual(self.tool("status", "no-such")[0], 2)
        self.assertEqual(self.calls(), [self.SSH + [ALIAS, sc.SCAN_ARCH_PROBE]] * 2)

    PORT = "/dev/serial/by-id/usb-Icom_test-if00-port0"
    DEVICE = "plughw:CARD=TestCard,DEV=0"

    def pcr(self, kind="none", port=PORT, device=DEVICE, data_file="pcr2500.json"):
        quiet = lambda _: None  # noqa: E731
        for field, value in (("receiver.kind", kind), ("radio.family", "icom-pcr"), ("radio.data_file", data_file),
                             ("cat.port", port), ("sound_card.device", device)):
            sc.cmd_set(self.root, LABEL, field, value, out=quiet)

    PCR_FILES = ["tools/cat_guard.py", "tools/radio_cat.py", "tools/radio_drivers.py", "tools/radio_mode.py",
                 "plans/radios/pcr2500.json"]

    def test_install_on_an_icom_pcr_station_runs_the_radio(self):
        self.pcr()
        rc, lines = self.tool("install", LABEL)
        self.assertEqual(rc, 0, lines)
        calls = self.calls()
        self.assertEqual(calls, [
            self.SSH + [ALIAS, sc.SCAN_ARCH_PROBE],
            self.SSH + [ALIAS, ts.STOP],
            self.SSH + [ALIAS, ts.PREP],
            ["scp", "-q", "-p", *self.SSH[1:], os.path.join(self.pi, "ale-scan"),
             *(os.path.join(REPO, f) for f in self.PCR_FILES), RUN_SH, ts.LOG_WRITER,
             os.path.join(REPO, "deploy", "tester-scan", "view.py"), f"{ALIAS}:ale-scan/"],
            self.SSH + [ALIAS, ts.put_cmd("hfn-pcr")],
            self.SSH + [ALIAS, ts.put_cmd("receiver.conf")],
            self.SSH + [ALIAS, ts.CRON],
            self.SSH + [ALIAS, ts.START],
        ])
        flat = "\n".join(json.dumps(c) for c in calls) + "\n".join(lines)
        self.assertNotIn(self.PORT, flat)  # the station's port and device go over stdin only
        self.assertNotIn(self.DEVICE, flat)
        self.assertEqual(lines[1], f"{LABEL}: copied ale-scan, cat_guard.py, radio_cat.py, radio_drivers.py, "
                                   "radio_mode.py, pcr2500.json, run.sh, rotate_log.py and view.py to ~/ale-scan")
        self.assertEqual(lines[2], f"{LABEL}: wrote hfn-pcr and receiver.conf; receiver Icom IC-PCR2500; plan hfn-pcr: "
                                   "9 HFN = 9 channels, 2 ch/s (Td 500 ms, listen 475 ms, cycle 4.5 s)")
        d = os.path.join(self.home, "ale-scan")
        self.assertEqual(read(os.path.join(d, "receiver.conf")),
                         f"source cat-audio\nname Icom IC-PCR2500\nplan hfn-pcr\nplan_sets 9 HFN = 9 channels, 2 ch/s\n"
                         f"data_file pcr2500.json\n"
                         f"cat_port {self.PORT}\naudio_device {self.DEVICE}\n")
        for name in ("receiver.conf", "hfn-pcr"):
            self.assertEqual(os.stat(os.path.join(d, name)).st_mode & 0o777, 0o600, name)
            self.assertNotIn("CUI", read(os.path.join(d, name)), name)  # HFN only: no mark
        plan = read(os.path.join(d, "hfn-pcr")).splitlines()
        self.assertIn("receiver audio", plan)
        self.assertIn("scan_rate 2", plan)
        self.assertIn("dwell 0.5", plan)
        self.assertIn("rate 48000", plan)
        self.assertFalse([x for x in plan if x.startswith("wwv")])  # the radio cannot be tuned to WWV for the clock
        chans = [int(x.split()[1]) for x in plan if x.startswith("chan ")]
        rtl = [int(x.split()[1]) for x in read(os.path.join(REPO, sc.SCAN_PLAN)).splitlines() if x.startswith("chan ")]
        self.assertEqual(chans, rtl)
        self.assertEqual(len(chans), 9)
        self.assertEqual([x for x in plan if x.startswith("window ")], [f"window {hz} {hz}" for hz in rtl])
        self.wait_for(lambda: "run.sh: ale-scan starting" in self.scan_log(), "run.sh logged no start")
        self.assertRegex(self.scan_log(),
                         r"(?m)^\S+Z run\.sh: receiver Icom IC-PCR2500\n\S+Z run\.sh: ale-scan starting$")
        rc, lines = self.tool("status", LABEL)
        self.assertEqual(lines[4], f"{LABEL}: receiver Icom IC-PCR2500")
        self.assertNotIn("marking", "\n".join(lines))  # HFN only: no extra set, no marking
        self.assertNotIn("CUI", self.scan_log())

    def test_the_radio_wins_over_a_stale_rtl_sdr_and_back(self):
        self.pcr(kind="rtl-sdr")  # the dongle gave way to the radio; the profile still names it
        rc, lines = self.tool("install", LABEL)
        self.assertEqual(rc, 0, lines)
        self.assertIn("receiver Icom IC-PCR2500", lines[2])
        quiet = lambda _: None  # noqa: E731
        sc.cmd_set(self.root, LABEL, "radio.family", "unknown", out=quiet)
        rc, lines = self.tool("install", LABEL)
        self.assertEqual(rc, 0, lines)
        self.assertIn("receiver RTL-SDR", lines[2])
        self.assertTrue(read(os.path.join(self.home, "ale-scan", "receiver.conf")).startswith("source rtlsdr\n"))
        self.assertNotIn(self.PORT, read(os.path.join(self.home, "ale-scan", "receiver.conf")))

    def test_dry_run_shows_the_payload_and_changes_nothing(self):
        self.pcr()
        rc, lines = self.tool("install", "--dry-run", LABEL)
        self.assertEqual(rc, 0, lines)
        self.assertEqual(self.calls(), [self.SSH + [ALIAS, sc.SCAN_ARCH_PROBE]])
        self.assertFalse(os.path.exists(os.path.join(self.home, "ale-scan")))
        self.assertEqual(lines, [
            f"{LABEL}: dry run: receiver Icom IC-PCR2500 (icom-pcr); nothing on the station changes",
            f"{LABEL}: would copy ale-scan from {os.path.join(self.pi, 'ale-scan')}",
            *(f"{LABEL}: would copy {os.path.basename(f)} from {os.path.join(REPO, f)}" for f in self.PCR_FILES),
            f"{LABEL}: would copy run.sh from {RUN_SH}",
            f"{LABEL}: would copy rotate_log.py from {ts.LOG_WRITER}",
            f"{LABEL}: would copy view.py from {ts.VIEW}",
            f"{LABEL}: would write hfn-pcr (hfn-pcr: 9 HFN = 9 channels, 2 ch/s "
            "(Td 500 ms, listen 475 ms, cycle 4.5 s))",
            f"{LABEL}: would write receiver.conf (mode 0600: source, name, plan, plan_sets, data_file, cat_port, "
            "audio_device)",
            f"{LABEL}: plan hfn-pcr: 9 HFN = 9 channels, 2 ch/s (Td 500 ms, listen 475 ms, cycle 4.5 s)"])
        self.assertNotIn(self.PORT, "\n".join(lines))
        for cmd in ("status", "stop", "start"):
            self.assertEqual(self.tool(cmd, "--dry-run", LABEL), (2, ["refused: --dry-run is for install only"]))

    def test_radio_refusals_before_any_remote_change(self):
        cases = [
            (dict(port="unknown"), "cat.port is unknown"),
            (dict(device="unknown"), "sound_card.device is unknown"),
            (dict(port="/dev/ttyUSB0;reboot"), "cat.port is not of a shape"),
            (dict(device="hw:0 $(id)"), "sound_card.device is not of a shape"),
            (dict(data_file="unknown"), "radio.data_file is not a data file"),
            (dict(data_file="none"), "radio.data_file is not a data file"),
        ]
        for kw, why in cases:
            self.pcr(**kw)
            rc, lines = self.tool("install", LABEL)
            self.assertEqual(rc, 2, kw)
            self.assertIn(why, lines[-1], kw)
            for v in kw.values():
                if v not in ("unknown", "none"):
                    self.assertNotIn(v, lines[-1])
        self.assertEqual(self.calls(), [])  # refused before the architecture probe

    def test_unreachable_is_refused(self):
        for cmd in ("install", "status", "stop", "start"):
            rc, lines = self.tool(cmd, LABEL, FAKE_FAIL="unreachable")
            self.assertEqual(rc, 2, cmd)
            self.assertIn("cannot be reached over ssh (exit 255)", lines[-1])
            self.assertNotIn(ALIAS, "\n".join(lines))

    def test_start_when_not_installed_is_refused(self):
        rc, lines = self.tool("start", LABEL)
        self.assertEqual((rc, lines), (2, ["refused: the long-running scanner is not installed on the station"]))


class Plan(unittest.TestCase):
    """The radio's plan: the RTL plan's channels in the driver's HF range, 141B's scan rate kept or refused."""

    def spec(self, cat=0.016, after=0, handover=0):
        return {"family": "icom-pcr", "model": "Icom IC-PCR2500",
                "settle_s": {"cat": cat, "after_set": after, "handover": handover}}

    def test_the_data_files_timing_keeps_2_channels_per_second(self):
        spec = ts.radio_spec("pcr2500.json")
        self.assertEqual((spec["settle_s"]["cat"], spec["settle_s"]["after_set"]), (0.016, 0))
        lines, chans, rate, td, counts, listen = ts.pcr_plan(spec)
        self.assertAlmostEqual(listen * 1e3, 479, delta=4.5)  # CAT p95 budgets more than the typical tune
        self.assertEqual((chans, rate, td, counts), (9, 2, 0.5, [("HFN", 9)]))

    def test_handover_alone_can_leave_under_one_word(self):
        ts.pcr_plan(self.spec(cat=0.100, handover=0.008))  # exactly Trw
        with self.assertRaises(sc.Refused) as cm:
            ts.pcr_plan(self.spec(cat=0.100, handover=0.0091))
        self.assertIn("hand-over 9.1 ms", str(cm.exception))

    def test_timing_that_leaves_under_one_word_is_refused_not_loosened(self):
        ts.pcr_plan(self.spec(cat=0.108))  # 500 - 108 = 392 ms: one word, just
        for cat, after in ((0.109, 0), (0.016, 0.1), (0.2, 0.2)):
            with self.assertRaises(sc.Refused) as cm:
                ts.pcr_plan(self.spec(cat, after))
            self.assertIn("this scan rate cannot be kept on this radio", str(cm.exception))

    def test_a_data_file_of_another_family_is_refused(self):
        with self.assertRaises(sc.Refused) as cm:
            ts.radio_spec("ft817.json")  # station_char's profile check refuses the pair before this; this is the floor
        self.assertIn("is not a set-only icom-pcr radio", str(cm.exception))

    def test_unmeasured_cat_is_refused(self):
        os.makedirs(SCRATCH, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=SCRATCH, prefix="tester-scan-radios-") as d, \
                unittest.mock.patch.object(ts.sc, "RADIOS_DIR", d):
            doc = json.loads(read(os.path.join(REPO, "plans", "radios", "pcr2500.json")))
            doc["settle_s"]["cat"] = None
            write(os.path.join(d, "pcr2500.json"), json.dumps(doc))
            with self.assertRaises(sc.Refused) as cm:
                ts.radio_spec("pcr2500.json")
        self.assertIn("settle_s.cat is not measured", str(cm.exception))

    def test_only_channels_in_the_radios_hf_range(self):
        os.makedirs(SCRATCH, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=SCRATCH, prefix="tester-scan-plan-") as d:
            path = write(os.path.join(d, "plan"), "service amateur\nrate 2000000\nbw_khz 1600\ndwell 0.5\n"
                         "scan_rate 2\nwindow 1000000 1000000\nwindow 7102000 7102000\nwindow 50500000 50500000\n"
                         "chan 1000000 X amateur\nchan 7102000 07DALE amateur plus auto\nchan 50500000 Y amateur\n")
            with unittest.mock.patch.object(ts.sc, "SCAN_PLAN", path):
                lines, chans, rate, td, _, _ = ts.pcr_plan(self.spec())
        self.assertEqual(chans, 1)
        self.assertEqual([x for x in lines if x.startswith(("chan", "window"))],
                         ["window 7102000 7102000", "chan 7102000 07DALE amateur plus auto"])


class ExtraSets(unittest.TestCase):
    """scan.extra_qrg_file and scan.extra_qrg_groups: a station's opt-in extra scan groups, read from a .qrg, added
    to the radio's plan as MARS channels at 2 channels per second, written only to the station. The .qrg here is
    synthetic: its frequencies are made up and computed when the test runs, so no literal of one is in this file."""

    SSH, PORT, DEVICE = Station.SSH, Station.PORT, Station.DEVICE  # Station's scratch station, not its tests
    tool, calls, pcr, tearDown = Station.tool, Station.calls, Station.pcr, Station.tearDown

    def hfn(self):
        return [int(x.split()[1]) for x in read(os.path.join(REPO, sc.SCAN_PLAN)).splitlines() if x.startswith("chan ")]

    def setUp(self):
        Station.setUp(self)
        made = [2_000_000 + 1_713_271 * k + 337 * k * k for k in range(1, 10)]  # made up, in 1.8-30 MHz
        self.assertTrue(all(1_800_000 <= hz <= 29_999_990 for hz in made))
        self.assertFalse(set(made) & set(self.hfn()))
        self.only_nvis, self.only_day, self.shared, self.other = made[:4], made[4:6], made[6], made[7:]
        self.low, self.high = 1_234_563, 31_234_567  # below 1.6 MHz; above the radio's HF range
        self.on_hfn = self.hfn()[3]  # an HFN dial in the group too: the HFN set keeps it
        rows = ([(hz, 2) for hz in self.only_nvis] + [(self.low, 2), (self.high, 2), (self.on_hfn, 2)]
                + [(hz, 4) for hz in self.only_day] + [(self.shared, 6)] + [(hz, 1) for hz in self.other])
        self.qrg = write(os.path.join(self.tmp.name, "TEST.QRG"),
                         'SCANGROUP 1 LABEL "OTHER NET"\nSCANGROUP 2 LABEL "TEST NVIS"\nSCANGROUP 3 LABEL "TEST DAY"\n'
                         + "".join(f"ADD CHANNEL {hz} USB {hz} USB {mask} 3 SELF 0 15 0 0 1 0\n" for hz, mask in rows))
        self.secret = made + [self.low, self.high]
        self.pcr()

    def extra(self, path=None, groups="TEST NVIS, TEST DAY", service="mars"):
        quiet = lambda _: None  # noqa: E731
        sc.cmd_set(self.root, LABEL, "scan.extra_qrg_file", path or self.qrg, out=quiet)
        sc.cmd_set(self.root, LABEL, "scan.extra_qrg_groups", groups, out=quiet)
        sc.cmd_set(self.root, LABEL, "scan.extra_qrg_service", service, out=quiet)

    def secrets_in(self, text):
        return [hz for hz in self.secret if str(hz) in text or f"{hz / 1e3:.1f}" in text or f"{hz / 1e3:g}" in text]

    def test_no_extra_set_unless_the_profile_names_one(self):
        rc, lines = self.tool("install", "--dry-run", LABEL)
        self.assertEqual(rc, 0, lines)
        self.assertEqual(lines[-1], f"{LABEL}: plan hfn-pcr: 9 HFN = 9 channels, 2 ch/s "
                                    "(Td 500 ms, listen 475 ms, cycle 4.5 s)")
        _, profile, _ = sc.load_instance(self.root, LABEL)
        self.assertEqual(ts.extra_sets(profile), (None, []))
        self.extra(path="none", groups="none", service="none")
        _, profile, _ = sc.load_instance(self.root, LABEL)
        self.assertEqual(ts.extra_sets(profile), (None, []))
        old = json.loads(read(os.path.join(self.root, LABEL, "profile.json")))
        del old["scan"]  # an instance made before the fields
        self.assertEqual(sc.check_profile(old), [])
        self.assertEqual(ts.extra_sets(old), (None, []))

    def test_the_plan_merges_the_groups_after_hfn_tagged_mars(self):
        self.extra()
        rc, lines = self.tool("install", LABEL)
        self.assertEqual(rc, 0, lines)
        summary = "9 HFN + 5 TEST NVIS + 2 TEST DAY = 16 channels, 2 ch/s"
        self.assertEqual(lines[2], f"{LABEL}: wrote hfn-pcr and receiver.conf; receiver Icom IC-PCR2500; plan hfn-pcr: "
                                   f"{summary} (Td 500 ms, listen 475 ms, cycle 8 s); marking CUI")
        d = os.path.join(self.home, "ale-scan")
        self.assertIn(f"\nplan_sets {summary}\n", read(os.path.join(d, "receiver.conf")))
        self.assertTrue(read(os.path.join(d, "receiver.conf")).endswith("\nmarking CUI\n"))
        for name in ("hfn-pcr", "receiver.conf"):  # the plan holds the .qrg's frequencies: it needs the mark most
            self.assertTrue(read(os.path.join(d, name)).startswith("# CUI\n"), name)
            self.assertEqual(read(os.path.join(d, name)).count("# CUI"), 1, name)
        self.assertEqual(os.stat(os.path.join(d, "hfn-pcr")).st_mode & 0o777, 0o600)
        plan = read(os.path.join(d, "hfn-pcr")).splitlines()
        self.assertIn("services amateur mars", plan)
        for line in ("scan_rate 2", "dwell 0.5", "receiver audio", "rate 48000", "bw_khz 3"):
            self.assertIn(line, plan)
        chans = [x.split() for x in plan if x.startswith("chan ")]
        windows = [x.split() for x in plan if x.startswith("window ")]
        self.assertEqual(len(chans), 16)
        self.assertEqual([[w[1]] for w in windows], [[w[2]] for w in windows])  # one channel a window, centre = dial
        self.assertEqual([int(c[1]) for c in chans], [int(w[1]) for w in windows])
        hfn = [c for c in chans if c[3] == "amateur"]
        mars = [c for c in chans if c[3] == "mars"]
        self.assertEqual([int(c[1]) for c in hfn], self.hfn())  # HFN first, and it keeps its own dial
        self.assertEqual(chans[:9], hfn)
        self.assertEqual(sorted(int(c[1]) for c in mars), sorted(self.only_nvis + [self.shared] + self.only_day))
        self.assertEqual({int(c[1]): c[2].rsplit("-", 1)[0] for c in mars},
                         {**{hz: "TEST-NVIS" for hz in self.only_nvis + [self.shared]},
                          **{hz: "TEST-DAY" for hz in self.only_day}})
        self.assertTrue(all(len(c) == 4 for c in mars))  # no plus or auto: those are HFLINK's marks
        for hz in (self.low, self.high, *self.other):
            self.assertNotIn(str(hz), "\n".join(plan))
        rc, lines = self.tool("status", LABEL)
        self.assertEqual(lines[4], f"{LABEL}: receiver Icom IC-PCR2500")  # status's sed reads past "# CUI"
        self.assertEqual(lines[5], f"{LABEL}: plan {summary}")
        self.assertEqual(lines[-1], f"{LABEL}: marking CUI")
        Station.wait_for(self, lambda: "run.sh: ale-scan starting" in Station.scan_log(self), "run.sh logged no start")
        self.assertEqual(Station.scan_log(self).splitlines()[0], "CUI", "the new log starts with the banner")
        Station.wait_for(self, lambda: os.path.exists(os.path.join(d, "view.log")), "run.sh started no page")
        self.assertEqual(read(os.path.join(d, "view.log")), "CUI\n")
        self.assertRegex(Station.scan_log(self), r"(?m)^\S+Z run\.sh: receiver Icom IC-PCR2500$",
                         "run.sh's read_conf read past \"# CUI\"")
        self.assertEqual(view.receiver_name(os.path.join(d, "receiver.conf")), "Icom IC-PCR2500")
        self.assertEqual(view.plan_labels(os.path.join(d, "receiver.conf")), ["HFN", "TEST NVIS", "TEST DAY"])
        self.assertEqual(view.marking(os.path.join(d, "receiver.conf")), "CUI")
        self.ale_scan_loads(os.path.join(d, "hfn-pcr"), 16)

    def ale_scan_loads(self, plan, chans):
        """ale-scan's own load_plan takes the marked plan, and the same plan with a bare "CUI" first line is refused:
        the "#" is what makes the mark a comment. Run with the host build, build/ale-scan; the
        CAT helper is a path that does not exist, so nothing is started past the plan; skipped when there is no build."""
        exe = os.path.join(REPO, "build", "ale-scan")
        if not os.access(exe, os.X_OK):
            self.skipTest("no host ale-scan build in build/")
        bare = os.path.join(self.tmp.name, "bare-plan")
        write(bare, read(plan).replace("# CUI\n", "CUI\n", 1))
        said = {}
        for p in (plan, bare):
            r = subprocess.run([exe, "--source", "cat-audio", "--plan", p, "--data-file", "none.json", "--cat-port",
                                "/dev/null", "--audio-device", "none", "--cat-helper",
                                os.path.join(self.tmp.name, "no-such-helper")],
                               stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
            said[p] = r.stderr
        self.assertIn(f"ale-scan: {chans} channels in ", said[plan])
        self.assertNotIn("unknown key", said[plan])
        self.assertIn("ale-scan: line 1: unknown key CUI", said[bare])

    def test_the_dry_run_names_the_sets_and_counts_only(self):
        self.extra(groups="TEST NVIS")
        rc, lines = self.tool("install", "--dry-run", LABEL)
        self.assertEqual(rc, 0, lines)
        self.assertEqual(lines[-1], f"{LABEL}: plan hfn-pcr: 9 HFN + 5 TEST NVIS = 14 channels, 2 ch/s "
                                    "(Td 500 ms, listen 475 ms, cycle 7 s)")
        self.assertEqual(lines[-2], f"{LABEL}: marking CUI")
        self.assertEqual(lines[-3], f"{LABEL}: would write receiver.conf (mode 0600: source, name, plan, plan_sets, "
                                    "data_file, cat_port, audio_device, marking)")
        self.assertEqual(self.secrets_in("\n".join(lines)), [])
        self.assertNotIn(self.qrg, "\n".join(lines))
        self.assertFalse(os.path.exists(os.path.join(self.home, "ale-scan")))

    def test_profile_fields_are_validated(self):
        quiet = lambda _: None  # noqa: E731
        for field, bad in (("scan.extra_qrg_file", "relative/AUTO.QRG"), ("scan.extra_qrg_file", "/a b/$(id)"),
                           ("scan.extra_qrg_groups", "2"), ("scan.extra_qrg_groups", "A,,B"),
                           ("scan.extra_qrg_groups", "TEST NVIS;rm"), ("scan.extra_qrg_groups", ""),
                           ("scan.extra_qrg_service", "MARS"), ("scan.extra_qrg_service", "a b")):
            with self.assertRaises(sc.Refused, msg=(field, bad)) as cm:
                sc.cmd_set(self.root, LABEL, field, bad, out=quiet)
            if len(bad) >= 3:  # the refusal names the field and its rule, never the value
                self.assertNotIn(bad, str(cm.exception))
        for field in ("scan.extra_qrg_file", "scan.extra_qrg_groups"):
            self.assertIn(field, sc.PRIVATE_TEXT)
        cases = [
            (dict(groups="unknown"), "are set together or not at all"),
            (dict(service="none"), "are set together or not at all"),
            (dict(service="both"), "scan.extra_qrg_service is not a service name"),
            (dict(service="amateur"), "scan.extra_qrg_service is the scan plan's own service"),
            (dict(path="/no/such/dir/X.QRG"), "scan.extra_qrg_file cannot be read"),
            (dict(path="/a/./b.qrg"), "scan.extra_qrg_file is not an absolute path"),
            (dict(groups="TEST NVIS, test nvis"), "not a list of distinct scan group labels"),
        ]
        for kw, why in cases:
            self.extra(**kw)
            rc, lines = self.tool("install", LABEL)
            self.assertEqual(rc, 2, kw)
            self.assertIn(why, lines[-1], kw)
        self.assertEqual(self.calls(), [])  # refused before the architecture probe

    def test_an_unknown_group_label_is_refused(self):
        for groups, why in (("TEST NVIS, NO SUCH NET", "the .qrg has no scan group labelled 'NO SUCH NET'"),
                            ("EMPTY", "the .qrg has no scan group labelled 'EMPTY'")):
            self.extra(groups=groups)
            rc, lines = self.tool("install", "--dry-run", LABEL)
            self.assertEqual((rc, len(lines)), (2, 1), lines)
            self.assertIn(why, lines[0])
        with open(self.qrg, "a") as f:
            f.write(f'SCANGROUP 4 LABEL "LOW ONLY"\nADD CHANNEL {self.low} USB {self.low} USB 8 3 SELF 0 15 0 0 1 0\n')
        self.extra(groups="low only")
        rc, lines = self.tool("install", LABEL)
        self.assertEqual(rc, 2)
        self.assertIn("scan group 'LOW ONLY' has no channel in the radio's HF range", lines[0])
        self.assertEqual(self.calls(), [])

    def test_an_rtl_sdr_station_takes_no_extra_set(self):
        quiet = lambda _: None  # noqa: E731
        sc.cmd_set(self.root, LABEL, "radio.family", "unknown", out=quiet)
        sc.cmd_set(self.root, LABEL, "receiver.kind", "rtl-sdr", out=quiet)
        self.extra()
        rc, lines = self.tool("install", LABEL)
        self.assertEqual(rc, 2)
        self.assertIn("are for the icom-pcr receiver only", lines[0])
        self.assertEqual(self.calls(), [])

    def test_no_mars_frequency_reaches_a_committed_path(self):
        """The plan goes to the station over ssh's stdin only: no frequency of the .qrg is in any ssh or scp
        argument, any line printed, or any file git tracks or could pick up in this checkout."""
        self.extra()
        rc, dry = self.tool("install", "--dry-run", LABEL)
        self.assertEqual(rc, 0, dry)
        rc, lines = self.tool("install", LABEL)
        self.assertEqual(rc, 0, lines)
        rc, status = self.tool("status", LABEL)
        self.assertEqual(self.secrets_in("\n".join(dry + lines + status)), [])
        self.assertEqual(self.secrets_in("\n".join(json.dumps(c) for c in self.calls())), [])
        self.assertEqual(len(self.secrets_in(read(os.path.join(self.home, "ale-scan", "hfn-pcr")))), 7)  # it got there
        self.assertTrue(subprocess.run(["git", "-C", REPO, "check-ignore", "-q", self.qrg]).returncode == 0)
        pats = [x for hz in self.secret for x in ("-e", str(hz))]
        got = subprocess.run(["git", "-C", REPO, "grep", "--untracked", "-I", "-l", "-F", *pats],
                             capture_output=True, text=True, timeout=120)
        self.assertEqual((got.returncode, got.stdout), (1, ""), "a made-up frequency is in a path git could commit")
        for path in ("plans/amateur", "plans/services"):  # no committed plan holds a MARS service line
            got = subprocess.run(["git", "-C", REPO, "grep", "-l", "-E", r"^(service|services|chan .*) .*\bmars\b",
                                  "--", path], capture_output=True, text=True, timeout=60)
            self.assertEqual(got.stdout, "", path)


class Host(unittest.TestCase):
    def test_the_host_is_one_literal_argv_element(self):
        self.assertEqual(ts.ssh_argv(ALIAS, "true")[-2:], [ALIAS, "true"])
        self.assertEqual(ts.scp_argv(ALIAS, ["a"])[-1], f"{ALIAS}:ale-scan/")
        for bad in ("a b", "$(touch x)", "`id`", "192.0.2.5", "-oProxyCommand=x", "host;rm", "user@host", "",
                    "Host", "h", "a" * 64, "~", "${HOME}"):
            with self.assertRaises(sc.Refused, msg=bad):
                ts.ssh_argv(bad, "true")
            with self.assertRaises(sc.Refused, msg=bad):
                ts.scp_argv(bad, ["a"])

    def test_remote_commands_name_no_host(self):
        for cmd in (ts.STOP, ts.START, ts.PREP, ts.CRON, ts.STATUS):
            self.assertNotIn(ALIAS, cmd)
            self.assertNotRegex(cmd, r"\bsudo\b")
            self.assertLessEqual(set(re.findall(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", cmd)), {"127.0.0.1"})


class Runner(unittest.TestCase):
    def test_rotates_while_the_scanner_is_still_running(self):
        with tempfile.TemporaryDirectory() as home:
            scan = os.path.join(home, "ale-scan")
            os.mkdir(scan)
            shutil.copy(RUN_SH, scan)
            logger = os.path.join(REPO, "deploy", "tester-scan", "rotate_log.py")
            shutil.copy(logger, scan)
            write(os.path.join(scan, "view.py"), "import time; time.sleep(30)\n")
            write(os.path.join(scan, "ale-scan"),
                  "#!/bin/sh\nprintf '%2048s\\n' bench-frame\nprintf '%s\\n' still-scanning\nexec sleep 30\n",
                  0o755)
            log = os.path.join(scan, "ale-scan.log")
            with open(log, "wb") as f:
                f.truncate(50 * 1024 * 1024 - 1024)
            with subprocess.Popen([os.path.join(scan, "run.sh")], env={**os.environ, "HOME": home},
                                  start_new_session=True, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL) as proc:
                try:
                    deadline = time.monotonic() + 5
                    while time.monotonic() < deadline:
                        if os.path.isfile(log + ".1") and "still-scanning" in view.tail(log):
                            break
                        time.sleep(0.05)
                    self.assertTrue(os.path.isfile(log + ".1"), "no rotation during the live scan")
                    self.assertIn("still-scanning", view.tail(log))
                    self.assertEqual(view.LogState(log).update()[0][1], "ale-scan starting")
                    self.assertLessEqual(os.path.getsize(log), 50 * 1024 * 1024)
                    self.assertLessEqual(os.path.getsize(log + ".1"), 50 * 1024 * 1024)
                    self.assertIsNone(proc.poll())
                finally:
                    os.killpg(proc.pid, signal.SIGTERM)
                    proc.wait(timeout=5)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and not any("run.sh: stopped" in line for line in view.tail(log)):
                time.sleep(0.05)
            self.assertTrue(any("run.sh: stopped" in line for line in view.tail(log)))

    def test_rotation_carries_the_source_and_minute_lines(self):
        """Issue #177: a new log starts with run.sh's newest line, ale-scan's source line and its newest minute line, so
        the page judges a new log as it judged the old (without them, a rotation read as no minute line)."""
        sys.path.insert(0, os.path.join(REPO, "deploy", "tester-scan"))
        import io
        import rotate_log
        os.makedirs(SCRATCH, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=SCRATCH, prefix="tester-scan-rot-") as d:
            log = os.path.join(d, "ale-scan.log")
            now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            minute = (f"ale-scan: cat-audio: last 60 s to {now}: 110 visits, interval p50 510 ms max 530 ms (Td 500 ms), "
                      "0 held past their listen by ALE activity, 0 words\n")
            lines = [f"{now} run.sh: receiver Icom IC-PCR2500\n", f"{now} run.sh: ale-scan starting\n",
                     "ale-scan: source cat-audio\n", minute] + ["x" * 99 + "\n"] * 30 + ["after\n"]
            rotate_log.drain(io.BytesIO("".join(lines).encode()), log, limit=2000)
            self.assertTrue(os.path.exists(log + ".1"))
            self.assertEqual(read(log).splitlines()[:3], [f"{now} run.sh: ale-scan starting",
                                                          "ale-scan: source cat-audio", minute.strip()])
            self.assertEqual(view.listening_line(log), "yes")

    def test_a_marked_rotation_starts_every_log_with_the_banner(self):
        """Marking: run.sh's first line is the banner; every log rotate_log.py writes starts with it, once."""
        sys.path.insert(0, os.path.join(REPO, "deploy", "tester-scan"))
        import io
        import rotate_log
        os.makedirs(SCRATCH, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=SCRATCH, prefix="tester-scan-cui-") as d:
            log = os.path.join(d, "ale-scan.log")
            now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            minute = (f"ale-scan: cat-audio: last 60 s to {now}: 110 visits, interval p50 510 ms max 530 ms (Td 500 ms), "
                      "0 held past their listen by ALE activity, 0 words\n")
            body = [f"{now} run.sh: receiver Icom IC-PCR2500\n", f"{now} run.sh: ale-scan starting\n",
                    "ale-scan: source cat-audio\n", minute] + ["x" * 99 + "\n"] * 50 + ["after\n"]
            rotate_log.drain(io.BytesIO(("CUI\n" + "".join(body)).encode()), log, limit=2000)
            self.assertTrue(os.path.exists(log + ".1"))
            new, old = read(log).splitlines(), read(log + ".1").splitlines()
            self.assertEqual(new[:4], ["CUI", f"{now} run.sh: ale-scan starting", "ale-scan: source cat-audio",
                                       minute.strip()])
            self.assertEqual(old[0], "CUI")
            self.assertEqual((new.count("CUI"), old.count("CUI")), (1, 1))
            self.assertLessEqual(os.path.getsize(log), 2000)
            self.assertEqual(new[-1], "after")
            self.assertEqual(view.listening_line(log), "yes")
            # run.sh starts again: a log already marked is not marked twice
            rotate_log.drain(io.BytesIO(b"CUI\nagain\n"), log, limit=2000)
            self.assertEqual(read(log).splitlines().count("CUI"), 1)
            self.assertEqual(read(log).splitlines()[-1], "again")

    def test_an_unmarked_log_writer_writes_no_banner(self):
        sys.path.insert(0, os.path.join(REPO, "deploy", "tester-scan"))
        import io
        import rotate_log
        os.makedirs(SCRATCH, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=SCRATCH, prefix="tester-scan-nocui-") as d:
            log = os.path.join(d, "ale-scan.log")
            rotate_log.drain(io.BytesIO((("first\n" + "x" * 99 + "\n") * 30).encode()), log, limit=2000)
            self.assertTrue(os.path.exists(log + ".1"))
            for p in (log, log + ".1"):
                self.assertNotIn("CUI", read(p))
            self.assertEqual(read(log + ".1").splitlines()[0], "first")

    def test_run_sh_marks_new_and_existing_logs(self):
        conf = ("# CUI\nsource cat-audio\nname Icom IC-PCR2500\nplan hfn-pcr\ndata_file pcr2500.json\n"
                "cat_port /dev/serial/by-id/usb-x\naudio_device plughw:CARD=X,DEV=0\nmarking CUI\n")
        argv, log = self.run_once(conf)
        self.assertEqual(argv, ["--source", "cat-audio", "--plan", "hfn-pcr", "--data-file", "pcr2500.json",
                                "--cat-port", "/dev/serial/by-id/usb-x", "--audio-device", "plughw:CARD=X,DEV=0",
                                "--cat-helper", "./radio_cat.py"], "read_conf reads past the \"# CUI\" line")
        self.assertEqual(log[0], "CUI", "a new log starts with the banner")
        self.assertRegex(log[1], r"^\S+Z run\.sh: receiver Icom IC-PCR2500$")
        self.assertEqual(self.files["view.log"], "CUI\n", "the page's log too")
        argv, log = self.run_once(conf, pre={"ale-scan.log": "older line\n", "ale-scan.log.1": "oldest line\n"})
        self.assertEqual(log[:2], ["CUI", "older line"], "a log from before marking gets the banner at its top")
        self.assertEqual(self.files["ale-scan.log.1"], "CUI\noldest line\n")
        argv, log = self.run_once(conf, pre={"ale-scan.log": "CUI\nolder line\n"})
        self.assertEqual(log[:2], ["CUI", "older line"], "never twice")
        self.assertNotIn("ale-scan.log.mark.tmp", self.files)

    def test_run_sh_marks_nothing_without_the_marking_line(self):
        conf = ("source cat-audio\nname Icom IC-PCR2500\nplan hfn-pcr\ndata_file pcr2500.json\n"
                "cat_port /dev/serial/by-id/usb-x\naudio_device plughw:CARD=X,DEV=0\n")
        for text in (conf, conf + "marking cui\n", None):
            argv, log = self.run_once(text, files=("hfn-pcr", "pcr2500.json", "radio_cat.py", "hfn-rtlsdr"),
                                      pre={"ale-scan.log.1": "oldest line\n"})
            self.assertIsNotNone(argv, text)
            self.assertNotIn("CUI", "\n".join(log), text)
            self.assertRegex(log[0], r"^\S+Z run\.sh: receiver ", text)
            self.assertEqual(self.files["view.log"], "", text)
            self.assertEqual(self.files["ale-scan.log.1"], "oldest line\n", text)

    def run_once(self, conf, files=("hfn-pcr", "pcr2500.json", "radio_cat.py"), pre=None):
        """run.sh with conf as receiver.conf and an ale-scan that logs its argv, NUL-separated, then exits; the log.
        pre: {name: text} written beside run.sh first. self.files: {name: text} of the scan dir's files at the end."""
        os.makedirs(SCRATCH, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=SCRATCH, prefix="tester-scan-run-") as home:
            scan = os.path.join(home, "ale-scan")
            os.mkdir(scan)
            for f in (RUN_SH, os.path.join(REPO, "deploy", "tester-scan", "rotate_log.py")):
                shutil.copy(f, scan)
            write(os.path.join(scan, "view.py"), "import time; time.sleep(30)\n")
            write(os.path.join(scan, "ale-scan"), "#!/bin/sh\nprintf '%s\\0' \"$@\" > argv\nexec sleep 30\n", 0o755)
            for f in files:
                write(os.path.join(scan, f), "x\n")
            if conf is not None:
                write(os.path.join(scan, "receiver.conf"), conf, 0o600)
            for name, text in (pre or {}).items():
                write(os.path.join(scan, name), text)
            argv = os.path.join(scan, "argv")
            log = os.path.join(scan, "ale-scan.log")
            with subprocess.Popen([os.path.join(scan, "run.sh")], env={**os.environ, "HOME": home},
                                  start_new_session=True, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL) as proc:
                try:
                    deadline = time.monotonic() + 5
                    while time.monotonic() < deadline:
                        if os.path.exists(argv) and read(argv) or "receiver.conf:" in "".join(view.tail(log)):
                            break
                        time.sleep(0.05)
                    time.sleep(0.2)
                    got = read(argv).split("\0")[:-1] if os.path.exists(argv) else None
                    self.files = {f: read(os.path.join(scan, f)) for f in os.listdir(scan)
                                  if f.endswith((".log", ".log.1", ".tmp"))}
                    return got, view.tail(log)
                finally:
                    os.killpg(proc.pid, signal.SIGTERM)
                    proc.wait(timeout=5)

    # Issue #177: the scanner's arecord and CAT helper, slow to exit on TERM. ale-scan here is a sh script that dies on
    # TERM at once and leaves them, the hardest case: run.sh must wait for them itself.
    SLOW_ARECORD = ("#!/bin/bash\n: > arecord.started\ntrap 'sleep 1.5; : > arecord.exited; exit 0' TERM\n"
                    "while :; do sleep 0.1; done\n")
    DEAF_ARECORD = "#!/bin/bash\n: > arecord.started\ntrap '' TERM\nwhile :; do sleep 0.1; done\n"
    SLOW_CAT = ("import pathlib, signal, sys, time\n"
                "def bye(*_):\n    time.sleep(1.5)\n    pathlib.Path('cat.exited').write_text('x')\n    sys.exit(0)\n"
                "signal.signal(signal.SIGTERM, bye)\npathlib.Path('cat.started').write_text('x')\n"
                "while True:\n    time.sleep(0.1)\n")

    def stop_run(self, arecord):
        """run.sh on the radio, with an ale-scan that starts arecord and the CAT helper; TERM to the group once both
        are up. (s from the TERM to run.sh's exit, the pids of arecord and the helper, the scan dir, the log)."""
        os.makedirs(SCRATCH, exist_ok=True)
        home = tempfile.mkdtemp(dir=SCRATCH, prefix="tester-scan-stop-")
        self.addCleanup(shutil.rmtree, home, True)
        scan = os.path.join(home, "ale-scan")
        os.mkdir(scan)
        for f in (RUN_SH, os.path.join(REPO, "deploy", "tester-scan", "rotate_log.py")):
            shutil.copy(f, scan)
        write(os.path.join(scan, "view.py"), "import time; time.sleep(30)\n")
        for f in ("hfn-pcr", "pcr2500.json"):
            write(os.path.join(scan, f), "x\n")
        write(os.path.join(scan, "radio_cat.py"), self.SLOW_CAT)
        write(os.path.join(scan, "arecord"), arecord, 0o755)
        write(os.path.join(scan, "ale-scan"), f"#!/bin/sh\n./arecord &\n\"{sys.executable}\" -I ./radio_cat.py serve &\n"
                                              "echo $! > cat.pid\nwait\n", 0o755)
        write(os.path.join(scan, "receiver.conf"),
              "source cat-audio\nname Test radio\nplan hfn-pcr\ndata_file pcr2500.json\n"
              "cat_port /dev/serial/by-id/usb-test\naudio_device plughw:CARD=Test,DEV=0\n", 0o600)
        log = os.path.join(scan, "ale-scan.log")
        proc = subprocess.Popen([os.path.join(scan, "run.sh")], env={**os.environ, "HOME": home},
                                start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and not all(
                    os.path.exists(os.path.join(scan, f)) for f in ("arecord.started", "cat.started", "cat.pid")):
                time.sleep(0.05)
            time.sleep(0.2)
            cat_pid = int(read(os.path.join(scan, "cat.pid")))
            rec = [int(x) for x in subprocess.run(["pgrep", "-x", "-g", str(proc.pid), "arecord"],
                                                   capture_output=True, text=True).stdout.split()]
            self.assertEqual(len(rec), 1, "the fake arecord is running in run.sh's group")
            t0 = time.monotonic()
            os.killpg(proc.pid, signal.SIGTERM)
            time.sleep(0.5)
            os.kill(proc.pid, signal.SIGTERM)  # tools/tester_scan.py stop sends TERM again every 0.5 s
            proc.wait(timeout=20)
            took = time.monotonic() - t0
        finally:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
        return took, rec[0], cat_pid, scan, log

    @staticmethod
    def alive(pid):
        try:
            with open(f"/proc/{pid}/stat") as f:
                return f.read().rsplit(") ", 1)[1].split()[0] != "Z"
        except OSError:
            return False

    def test_stop_waits_for_the_scanners_arecord_and_cat_helper(self):
        took, rec, cat, scan, log = self.stop_run(self.SLOW_ARECORD)
        self.assertTrue(os.path.exists(os.path.join(scan, "arecord.exited")), "run.sh returned before arecord exited")
        self.assertTrue(os.path.exists(os.path.join(scan, "cat.exited")), "run.sh returned before the CAT helper exited")
        self.assertFalse(self.alive(rec) or self.alive(cat))
        self.assertGreaterEqual(took, 1.4, "run.sh waited through the children's 1.5 s")
        self.assertLess(took, 8, "and no longer than they took")
        lines = view.tail(log)
        self.assertRegex(lines[-1], r"^\S+Z run\.sh: stopped$")
        self.assertFalse(any("still running" in ln for ln in lines))

    def test_stop_kills_an_arecord_still_running_after_its_bound(self):
        took, rec, cat, scan, log = self.stop_run(self.DEAF_ARECORD)
        self.assertFalse(self.alive(rec), "the sound card is free when run.sh returns")
        self.assertFalse(self.alive(cat))
        self.assertGreaterEqual(took, 8)
        self.assertLess(took, 12, "inside tools/tester_scan.py stop's 12 s of TERM")
        lines = view.tail(log)
        self.assertRegex(lines[-2], r"^\S+Z run\.sh: stop: 1 of the scanner's processes still running after 8 s; "
                                    r"killed$")
        self.assertRegex(lines[-1], r"^\S+Z run\.sh: stopped$")

    def test_runs_the_radio_from_receiver_conf(self):
        conf = ("source cat-audio\nname Icom IC-PCR2500\nplan hfn-pcr\ndata_file pcr2500.json\n"
                "cat_port /dev/serial/by-id/usb-Icom_test-if00-port0\naudio_device plughw:CARD=Test Card,DEV=0\n")
        argv, log = self.run_once(conf)
        self.assertEqual(argv, ["--source", "cat-audio", "--plan", "hfn-pcr", "--data-file", "pcr2500.json",
                                "--cat-port", "/dev/serial/by-id/usb-Icom_test-if00-port0",
                                "--audio-device", "plughw:CARD=Test Card,DEV=0", "--cat-helper", "./radio_cat.py"])
        self.assertRegex(log[0], r"^\S+Z run\.sh: receiver Icom IC-PCR2500$")
        self.assertRegex(log[1], r"^\S+Z run\.sh: ale-scan starting$")

    def test_runs_the_rtl_sdr_from_receiver_conf_or_without_one(self):
        argv, log = self.run_once("source rtlsdr\nname RTL-SDR\nplan hfn-rtlsdr\n", files=("hfn-rtlsdr",))
        self.assertEqual(argv, ["--source", "rtlsdr", "--plan", "hfn-rtlsdr"])
        self.assertRegex(log[0], r"^\S+Z run\.sh: receiver RTL-SDR$")
        argv, log = self.run_once(None, files=())
        self.assertEqual(argv, ["--source", "rtlsdr", "--plan", "hfn-rtlsdr"])

    def test_a_receiver_conf_it_cannot_use_starts_nothing(self):
        good = {"source": "cat-audio", "name": "Icom IC-PCR2500", "plan": "hfn-pcr", "data_file": "pcr2500.json",
                "cat_port": "/dev/serial/by-id/usb-x", "audio_device": "plughw:CARD=X,DEV=0"}
        for change, why in (({"source": "rsp2"}, "source is neither rtlsdr nor cat-audio"),
                            ({"plan": "../hfn-pcr"}, "no plan beside run.sh"),
                            ({"plan": "missing"}, "no plan beside run.sh"),
                            ({"data_file": "../pcr2500.json"}, "no radio data file beside run.sh"),
                            ({"cat_port": "$(reboot)"}, "no cat_port"),
                            ({"audio_device": ""}, "no audio_device")):
            conf = "".join(f"{k} {v}\n" for k, v in {**good, **change}.items())
            argv, log = self.run_once(conf)
            self.assertIsNone(argv, change)
            self.assertRegex(log[0], rf"^\S+Z run\.sh: receiver\.conf: {re.escape(why)}; ale-scan not started, "
                                     r"trying again in 30 s$", change)
        argv, log = self.run_once("".join(f"{k} {v}\n" for k, v in good.items()), files=("hfn-pcr", "pcr2500.json"))
        self.assertIsNone(argv)
        self.assertIn("no radio_cat.py beside run.sh", log[0])

    def test_nothing_in_it_keys(self):
        text = read(RUN_SH)
        for word in ("ptt", "PTT", "--tx", "aplay", "transmit"):
            self.assertNotIn(word, text)

    def test_bash_parses_it(self):
        p = subprocess.run(["bash", "-n", RUN_SH], capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)

    def test_shellcheck_is_clean(self):
        if not shutil.which("shellcheck"):
            self.skipTest("shellcheck not installed")
        p = subprocess.run(["shellcheck", "-s", "bash", RUN_SH], capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)

    def test_it_is_executable_and_runs_the_hfn_plan_on_the_rtl_sdr(self):
        self.assertTrue(os.access(RUN_SH, os.X_OK))
        text = read(RUN_SH)
        self.assertIn('./ale-scan "${args[@]}" >&8 2>&1 &', text)
        self.assertIn("args=(--source rtlsdr --plan hfn-rtlsdr)", text)  # no receiver.conf: the RTL-SDR, as before
        self.assertIn("python3 -I view.py", text)
        self.assertIn("flock -n 9 || exit 0", text)


if __name__ == "__main__":
    unittest.main()
