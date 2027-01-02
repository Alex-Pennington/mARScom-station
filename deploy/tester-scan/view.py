#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""The tester's own page: what the long-running scanner on this Pi is doing (Tyr, Alex 2026-12-05).

  python3 -I view.py

run.sh starts it, as marscom, in ~/ale-scan. The Pi is headless, so the page is open to the tester's home LAN (Alex,
2026-12-07): http://<the Pi's LAN address>:8731/ or http://<hostname>.local:8731/ from any machine on his home
network, and http://127.0.0.1:8731/ on the Pi itself. It takes no arguments. Standard library only.

  Listens on 0.0.0.0:8731, every IPv4 address of the Pi, so a new DHCP lease needs no restart.
  Clients: only loopback 127.0.0.0/8, the private LANs 10.0.0.0/8, 172.16.0.0/12 and 192.168.0.0/16, and link-local
            169.254.0.0/16. Every other client, the marscom tunnel's 100.64.0.0/10 included, has its connection
            closed before its request is read.
  Host:     must be <name>:8731, where <name> is 127.0.0.1, localhost, this Pi's hostname, <hostname>.local, or an
            IPv4 address of this Pi (case-insensitive), read again on every request; anything else is 404. This keeps
            a page from another site out through DNS rebinding.

  GET /         one page, refreshed by a meta refresh every 10 s, no script and nothing loaded from elsewhere:
                when receiver.conf carries "marking CUI", a CUI banner at the very top and the very bottom of the
                page ("CUI" on its own, centred and bold: the CUI Program's banner marking, 32 CFR 2002.20; the
                station's logs and its local page say CUI, Alex 2026-12-08); a red NOT LISTENING banner at the top
                whenever the scanner is not listening, why and since when (listening() below; issue #177); whether
                ale-scan is running, what it scans, by the set labels of receiver.conf's plan_sets line ("HFN and TAS
                NVIS SOUTH"; HFN when there is no receiver.conf, as run.sh runs hfn-rtlsdr), and since when (from
                run.sh's own lines in ale-scan.log); the receiver in use (receiver.conf's name line; an RTL-SDR when
                there is no receiver.conf, as run.sh); the newest WWV or clock line ale-scan wrote; and the log's last
                40 lines from the current run's start (run.sh's newest "ale-scan starting" and its receiver line),
                HTML-escaped: an earlier receiver's errors are not shown as current.
  GET /healthz  "ok".
Anything else is 404. It reads only ale-scan.log and the name, plan_sets and marking lines of receiver.conf beside this
file (never its other lines, which hold the station's CAT port and audio device), and /proc/net/fib_trie for this Pi's
addresses; it writes nothing and takes no path from a request.

listening_line() is that rule as one line, "yes" or "no: WHY, since UTC": tools/tester_scan.py status runs it on the
station and prints it, never a log line.

Deployed by tools/tester_scan.py from deploy/tester-scan/view.py.
"""
import html
import http.server
import ipaddress
import os
import re
import socket
import sys
import threading
import time
from datetime import datetime, timezone

HOST = "0.0.0.0"
TEST_HOST = "127.0.0.1"  # the tests bind loopback only
PORT = 8731
HERE = os.path.dirname(os.path.abspath(__file__))
LOG = os.path.join(HERE, "ale-scan.log")
CONF_NAME = "receiver.conf"  # beside the log; run.sh's receiver
CONF_MAX_BYTES = 4096
RTL_NAME = "RTL-SDR"         # run.sh's receiver when there is no receiver.conf
NAME_LINE_RE = re.compile(r"^name ([A-Za-z0-9][A-Za-z0-9 ._()-]{0,59})$")
TAIL_LINES = 40
TAIL_MAX_BYTES = 1 << 20
REFRESH_S = 10
TITLE = "MARSCOM: your station"
SCANNING = "Your station is scanning"  # followed by the plan's set labels, when they are known
RTL_SETS = ["HFN"]           # run.sh's hfn-rtlsdr when there is no receiver.conf
PLAN_SETS_LINE_RE = re.compile(r"^plan_sets (.{1,300}) = \d{1,5} channels, [0-9.]{1,8} ch/s$")
SET_PART_RE = re.compile(r"^\d{1,4} ([A-Za-z0-9][A-Za-z0-9 ._()-]{0,39})$")  # one "COUNT LABEL" of plan_sets
MARKING = "CUI"              # receiver.conf's "marking CUI": tools/tester_scan.py MARKING
MARKING_LINE = "marking " + MARKING
STOPPED = "Your station's scanner is stopped"
DEAF = "Your station's scanner is running but not listening"
NOT_LISTENING = "NOT LISTENING"
STALE_S = 120  # issue #177: a cat-audio scanner with no minute line for 2 minutes is not listening
FIB_TRIE = "/proc/net/fib_trie"
TUNNEL = ipaddress.IPv4Network("100.64.0.0/10")  # the marscom WireGuard tunnel's range (CGNAT), never served
LANS = tuple(ipaddress.IPv4Network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))

# run.sh's own lines: "<UTC> run.sh: ale-scan starting", "... ale-scan exited N; restarting in 30 s", "... stopped"
RUNNER_RE = re.compile(rb"^(\S+) run\.sh: (ale-scan starting|ale-scan exited -?\d+; restarting in 30 s|stopped)$")
# The current run's start: run.sh's "ale-scan starting", and the "receiver NAME" line it writes just before it
RUN_START_RE = re.compile(r"^\S+ run\.sh: ale-scan starting$")
RECEIVER_LINE_RE = re.compile(r"^\S+ run\.sh: receiver ")
# ale-scan's own lines about WWV and the clock; its words are JSON on stdout and never start with "ale-scan: "
WWV_RE = re.compile(rb"^ale-scan: .*(?:\bWWV\b|\bwwv\b|\bclock\b)")
# Issue #177. ale-scan's source ("ale-scan: source cat-audio"), its line a minute on cat-audio (with its UTC time), and
# its loud failure ("ERROR <UTC> ale-scan: <cause>; exiting 1 to be started again"; FAIL is taken too).
SOURCE_RE = re.compile(rb"^ale-scan: source (\S+)")
MINUTE_RE = re.compile(rb"^ale-scan: cat-audio: last \d+ s to (\S+Z): ")
ERROR_RE = re.compile(rb"^(?:ERROR|FAIL) (\S+Z) ale-scan: (.+?)(?:; exiting .*)?$")
STAMP_RE = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.\d+)?Z$")


def check_address(host):
    """The address this page binds: 0.0.0.0. The tests bind 127.0.0.1; any other is refused."""
    if host not in (HOST, TEST_HOST):
        raise ValueError(f"view.py binds {HOST} only, not {host!r}")
    return host


def client_allowed(addr):
    """True for a client on loopback (127/8), a private LAN (10/8, 172.16/12, 192.168/16) or link-local (169.254/16);
    False for any other address, the tunnel's 100.64.0.0/10 among them, and for anything that is not IPv4."""
    try:
        ip = ipaddress.IPv4Address(addr)
    except ValueError:
        return False
    if ip in TUNNEL:
        return False
    return ip.is_loopback or ip.is_link_local or (ip.is_private and any(ip in n for n in LANS))


def parse_fib_trie(text):
    """This machine's own IPv4 addresses: every "/32 host LOCAL" entry in /proc/net/fib_trie's text."""
    out, last = set(), None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("|-- "):
            last = line[4:]
        elif line.startswith("/32 host LOCAL") and last is not None:
            out.add(last)
    return out


def local_addresses(path=FIB_TRIE):
    """This machine's IPv4 addresses now, read from /proc/net/fib_trie; an unreadable file gives none."""
    try:
        with open(path, encoding="ascii", errors="replace") as f:
            return parse_fib_trie(f.read())
    except OSError:
        return set()


def host_allowed(host, hostname, addresses):
    """True when the Host header is <name>:8731 and <name> (case-insensitive) is 127.0.0.1, localhost, hostname,
    <hostname>.local or one of addresses (this machine's IPv4 addresses). Anything else is False."""
    name, sep, port = (host or "").rpartition(":")
    if not sep or port != str(PORT):
        return False
    name = name.lower()
    names = {"127.0.0.1", "localhost"}
    hostname = (hostname or "").lower()
    if hostname:
        names |= {hostname, hostname + ".local"}
    if name in names:
        return True
    try:
        ip = ipaddress.IPv4Address(name)
    except ValueError:
        return False
    return str(ip) == name and name in addresses


class LogState:
    """The newest run.sh line and the newest WWV line in ale-scan.log, read once and then only as the log grows. A
    new file (run.sh moved the old one to ale-scan.log.1) or a shorter one is read again from its start."""

    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self.ino = None
        self.pos = 0
        self.reset()

    def reset(self):
        self.runner = None
        self.wwv = None
        self.start = None       # the current run's "ale-scan starting" time
        self.source = None      # the current run's source (ale-scan's "source NAME" line)
        self.minute = None      # the newest minute line's time: the last time a cat-audio scanner was heard listening
        self.error = None       # (time, cause): the current run's newest ERROR line
        self.down_since = None  # the first failure (ERROR line or exit) since the newest minute line

    def update(self):
        with self.lock:
            try:
                st = os.stat(self.path)
            except OSError:
                self.ino, self.pos = None, 0
                self.reset()
                return self.runner, self.wwv
            if st.st_ino != self.ino or st.st_size < self.pos:
                self.ino, self.pos = st.st_ino, 0
                self.reset()
            try:
                with open(self.path, "rb") as f:
                    f.seek(self.pos)
                    while True:
                        line = f.readline()
                        if not line.endswith(b"\n"):
                            break  # a partial last line is read when it is whole
                        self.pos += len(line)
                        line = line.rstrip(b"\r\n")
                        m = RUNNER_RE.match(line)
                        if m:
                            self.runner = (m.group(1).decode("ascii", "replace"), m.group(2).decode("ascii", "replace"))
                            if self.runner[1] == "ale-scan starting":
                                self.start, self.source, self.error = self.runner[0], None, None
                            elif self.runner[1] != "stopped" and self.down_since is None:
                                self.down_since = self.runner[0]  # an exit
                            continue
                        m = ERROR_RE.match(line)
                        if m:
                            self.error = (m.group(1).decode("ascii", "replace"), m.group(2).decode("utf-8", "replace"))
                            if self.down_since is None:
                                self.down_since = self.error[0]
                            continue
                        m = MINUTE_RE.match(line)
                        if m:
                            self.minute = m.group(1).decode("ascii", "replace")
                            self.down_since = None
                            continue
                        m = SOURCE_RE.match(line)
                        if m:
                            self.source = m.group(1).decode("ascii", "replace")
                        elif WWV_RE.match(line):
                            self.wwv = line.decode("utf-8", "replace")
            except OSError:
                pass
            return self.runner, self.wwv


def unix(stamp):
    """A log time (2026-12-08T02:44:03Z, or with .mmm) as Unix seconds; None when it is not one."""
    m = STAMP_RE.match(stamp or "")
    if not m:
        return None
    return datetime.strptime(m.group(1), "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp()


def plain(text, limit=200):
    """Printable ASCII only, at most limit characters: a cause from the log, said on the page and by status."""
    return "".join(c if " " <= c <= "~" else "?" for c in text)[:limit]


def listening(state, now=None):
    """(True, None, None) when the scanner is listening, else (False, why in plain words, since: a log time or None).
    Issue #177: on 2026-12-08 a scanner was deaf for 7 hours and the page said it was scanning. Not listening:
      run.sh has not started it, or it is stopped;
      ale-scan exited (run.sh starts it again 30 s later), since the first failure after its last minute line;
      ale-scan logged an ERROR line in this run (the audio stopped);
      on cat-audio, the newest minute line older than STALE_S, or none in this run past STALE_S from its start, or
      none yet in a run that follows a failure.
    The SDR sources write no minute line: a running SDR scanner is taken as listening."""
    now = time.time() if now is None else now
    if state.runner is None:
        return False, "the scanner has not been started: run.sh has written no line", None
    stamp, what = state.runner
    if what == "stopped":
        return False, "the scanner is stopped", stamp
    if what != "ale-scan starting":
        rc = what.split()[2].rstrip(";")
        why = f"ale-scan exited {rc}"
        if state.error:
            why += f" ({plain(state.error[1])})"
        return False, why + "; run.sh starts it again 30 s after each exit", state.down_since or stamp
    if state.error:
        return False, f"{plain(state.error[1])}; ale-scan is exiting", state.down_since or state.error[0]
    if state.source != "cat-audio":
        return True, None, None
    start, minute = unix(state.start), unix(state.minute)
    if minute is not None and start is not None and minute >= start:
        if now - minute <= STALE_S:
            return True, None, None
        return False, (f"ale-scan has written no minute line for {(now - minute) / 60:.0f} minutes: it is not hearing "
                       "audio"), state.minute
    if state.down_since:
        return False, "ale-scan is starting again after a failure and has not yet been heard listening", state.down_since
    if start is not None and now - start > STALE_S:
        return False, (f"ale-scan has written no minute line since it started {(now - start) / 60:.0f} minutes ago: "
                       "it is not hearing audio"), state.start
    return True, None, None


def listening_line(log=LOG, now=None):
    """listening() as one line: "yes", or "no: WHY, since TIME" ("no: WHY" when the time is not known)."""
    state = LogState(log)
    state.update()
    ok, why, since = listening(state, now)
    if ok:
        return "yes"
    return f"no: {why}" + (f", since {since}" if since else "")


def conf_lines(path):
    """receiver.conf's lines, at most CONF_MAX_BYTES of it; [] when it is absent, None when it cannot be read."""
    try:
        with open(path, "rb") as f:
            data = f.read(CONF_MAX_BYTES)
    except FileNotFoundError:
        return []
    except OSError:
        return None
    return data.decode("ascii", "replace").splitlines()


def receiver_name(path):
    """receiver.conf's name line, as run.sh names its receiver: RTL_NAME when the file is absent, None when it cannot
    be read or names none. Only the name line is read into the result."""
    lines = conf_lines(path)
    if lines == []:
        return RTL_NAME
    for line in lines or ():
        m = NAME_LINE_RE.match(line)
        if m:
            return m.group(1)
    return None


def plan_labels(path):
    """The scan plan's set labels from receiver.conf's plan_sets line ("9 HFN + 6 TAS NVIS SOUTH = 15 channels, 2
    ch/s" gives ["HFN", "TAS NVIS SOUTH"]), labels only: RTL_SETS when the file is absent (run.sh's hfn-rtlsdr), None
    when it cannot be read, has no plan_sets line, or the line is not of that shape."""
    lines = conf_lines(path)
    if lines == []:
        return list(RTL_SETS)
    for line in lines or ():
        m = PLAN_SETS_LINE_RE.match(line)
        if m:
            parts = [SET_PART_RE.match(x.strip()) for x in m.group(1).split(" + ")]
            return [x.group(1) for x in parts] if all(parts) else None
    return None


def marking(path):
    """MARKING when receiver.conf carries the line "marking CUI", else None."""
    return MARKING if MARKING_LINE in (conf_lines(path) or ()) else None


def said_sets(labels):
    """["HFN"] gives "HFN"; two give "HFN and TAS NVIS SOUTH"; more, "A, B and C"."""
    return labels[0] if len(labels) == 1 else ", ".join(labels[:-1]) + " and " + labels[-1]


def tail(path, n=TAIL_LINES, limit=TAIL_MAX_BYTES):
    """The last n lines of path, as text; at most `limit` bytes from its end are read."""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            end = f.tell()
            start, data = end, b""
            while start > 0 and data.count(b"\n") <= n and end - start < limit:
                step = min(8192, start, limit - (end - start))
                start -= step
                f.seek(start)
                data = f.read(step) + data
    except OSError:
        return []
    lines = data.decode("utf-8", "replace").splitlines()
    if start > 0 and lines:
        lines = lines[1:]  # the first may be cut
    return lines[-n:]


def this_run(lines):
    """The lines from the current run's start: run.sh's newest "ale-scan starting" (with the receiver line just before
    it). With no start among them, every line is the current run's (it started further back)."""
    starts = [i for i, x in enumerate(lines) if RUN_START_RE.match(x)]
    if not starts:
        return lines
    i = starts[-1]
    if i > 0 and RECEIVER_LINE_RE.match(lines[i - 1]):
        i -= 1
    return lines[i:]


def page(runner, wwv, lines, receiver=None, listen=None, sets=None, mark=None):
    """The page, as text. Every value from the log is escaped. listen: listening()'s answer; None, no banner. sets:
    plan_labels(), the set labels the heading names (None: the heading names none). mark: marking(); MARKING puts the
    CUI banner at the very top and the very bottom of the page, None puts none."""
    e = html.escape
    running = runner is not None and runner[1] == "ale-scan starting"
    deaf = listen is not None and not listen[0]
    out = ["<!DOCTYPE html>", '<html lang="en">', "<head>", '<meta charset="utf-8">',
           f'<meta http-equiv="refresh" content="{REFRESH_S}">', f"<title>{e(TITLE)}</title>",
           "<style>body{font-family:sans-serif;margin:1em}pre{white-space:pre-wrap;word-break:break-all}"
           ".down{background:#b00000;color:#fff;font-size:1.5em;font-weight:bold;padding:0.6em;margin-bottom:1em}"
           ".cui{text-align:center;font-weight:bold;margin:0.5em 0}"
           "</style>", "</head>", "<body>"]
    banner = f'<div class="cui">{e(mark)}</div>' if mark else None
    if banner:
        out.append(banner)
    if deaf:
        since = f" Since {e(listen[2])}." if listen[2] else ""
        out.append(f'<div class="down" role="alert">{e(NOT_LISTENING)}: your station is not hearing anything. '
                   f"{e(listen[1][:1].upper() + listen[1][1:])}.{since}</div>")
    scanning = f"{SCANNING} {said_sets(sets)}" if sets else SCANNING
    out.append(f"<h1>{e((DEAF if deaf else scanning) if running else STOPPED)}</h1>")
    if runner is not None:
        out.append(f"<p>Since {e(runner[0])}.</p>")
    out.append(f"<p>Receiver: {e(receiver)}.</p>" if receiver else "<p>Receiver: not named.</p>")
    out.append("<h2>WWV clock</h2>")
    out.append(f"<p>{e(wwv)}</p>" if wwv else "<p>No WWV clock line yet.</p>")
    out.append(f"<h2>Scanner log, this run, last {TAIL_LINES} lines</h2>")
    out.append("<pre>" + "\n".join(e(x) for x in lines) + "</pre>" if lines else "<p>No log yet.</p>")
    if banner:
        out.append(banner)
    out += ["</body>", "</html>", ""]
    return "\n".join(out)


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "marscom-view"
    sys_version = ""
    timeout = 10
    state = None  # a LogState, set by make_server
    conf = None   # receiver.conf's path, set by make_server

    def log_message(self, fmt, *args):
        pass  # a request line names nothing worth keeping

    def send(self, code, body, ctype):
        data = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def not_found(self):
        self.send(404, "not found\n", "text/plain; charset=utf-8")

    def __getattr__(self, name):
        if name.startswith("do_"):
            return self.not_found  # every other method: 404, never 501
        raise AttributeError(name)

    def do_GET(self):
        if not host_allowed(self.headers.get("Host", ""), socket.gethostname(), local_addresses()):
            return self.not_found()
        if self.path == "/healthz":
            return self.send(200, "ok\n", "text/plain; charset=utf-8")
        if self.path == "/":
            runner, wwv = self.state.update()
            with self.state.lock:  # the listening rule reads the state update() leaves
                listen = listening(self.state)
            return self.send(200, page(runner, wwv, this_run(tail(self.state.path)), receiver_name(self.conf), listen,
                                       plan_labels(self.conf), marking(self.conf)),
                             "text/html; charset=utf-8")
        return self.not_found()


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def verify_request(self, request, client_address):
        """A client off loopback and the private LANs has its connection closed before its request is read."""
        return client_allowed(client_address[0])


def make_server(host=HOST, port=PORT, log=LOG):
    """The server, bound to 0.0.0.0 (the tests give 127.0.0.1) and nothing else. port is PORT; the tests give 0."""
    check_address(host)
    handler = type("BoundHandler", (Handler,), {"state": LogState(log),
                                                "conf": os.path.join(os.path.dirname(os.path.abspath(log)), CONF_NAME)})
    srv = Server((host, port), handler)
    if srv.server_address[0] != host:
        srv.server_close()
        raise ValueError(f"view.py bound {srv.server_address[0]!r}, not {host}")
    return srv


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv:
        sys.stderr.write("view.py takes no arguments: it serves %s:%d to loopback and the private LAN only\n"
                         % (HOST, PORT))
        return 2
    srv = make_server()
    try:
        srv.serve_forever()
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
