#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""A seconds-long check of both stations before choice 6 sets up or keys anything (issue #228).

  prekey_check.py [--bare-from DIR|HOST:DIR] [--quick]

Per station, in this order, each one only when the one before passed (arq-transmitter does not ask the core, so it
is always read):
  line-api        the core answers {"cmd":"status"} on its line API (127.0.0.1:4100 on the station) with ok true
  check-services  the running core's own binary accepts the station's installed service tables:
                  <core> --check-services /etc/greybeard-ale/services, run in the core's working directory
  arq-transmitter with s5066-air = radio in gale-rx.conf: a program listens on the appa-tx port, so the STANAG 5066
                  transmitter program runs (issue #121). Read from /proc/net: it is never connected to, because
                  gale-rx is its only client. It does not prove that the program works
  t2              the T2 preflight on that station alone (agent_walk.py t2 --preflight-only --station STATION: the
                  checks T3's own PREFLIGHT makes, which hold at rest; the addresses from the bare files)
--services-dir DIR and --core-port N check a copy of the tables and another port instead (a proof of the red cases).
--quick leaves t2 out (the checks that need no bare files).

Read only: it reads each station over ssh and changes nothing, takes no lock and keys nothing. Output is one line
per check, "PASS|FAIL STATION CHECK: why", through the bare files' mask, then a last line "prekey: PASS" or
"prekey: FAIL STATION CHECK[, STATION CHECK...]". Exit 0 all pass; 1 a check failed; 2 a station cannot be asked
or the bare files are refused. scripts/test-menu.sh runs it first in choice 6 and as the `prekey` step, and stops
before scan cleanup or any setup when it is not 0.
"""
import argparse
import concurrent.futures
import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, HERE)
import fresh_station as fs  # noqa: E402

STATIONS = fs.STATIONS
SERVICES_DIR = "/etc/greybeard-ale/services"
CORE_PORT = 4100
ASK_S = 60
SSH = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]

# Runs on the station (python3 -I - PORT DIR [CORE]): prints one JSON object, {"api": [ok, why], "tables": [ok, why],
# "arq": [ok, why]}.
# CORE overrides the running core's binary (tests only; empty: the running core's own /proc/PID/exe and cwd).
REMOTE = r'''
import json, os, socket, subprocess, sys
port, sdir, core = int(sys.argv[1]), os.path.expanduser(sys.argv[2]), sys.argv[3]
res = {}
try:
    s = socket.create_connection(("127.0.0.1", port), timeout=5)
    s.settimeout(5)
    s.sendall(b'{"cmd":"status"}\n')
    buf = b""
    while not buf.endswith(b"\n"):
        c = s.recv(1 << 20)
        if not c:
            break
        buf += c
    s.close()
    st = json.loads(buf)
    res["api"] = [st.get("ok") is True, "status ok" if st.get("ok") is True else "status ok is not true"]
except Exception as e:
    res["api"] = [False, "no answer on the line API (%s)" % type(e).__name__]
try:
    if core:
        exe, cwd = core, os.getcwd()
    else:
        p = subprocess.run(["pgrep", "-x", "-o", "appliance-core"], capture_output=True, text=True)
        pid = p.stdout.split()[0] if p.returncode == 0 and p.stdout.split() else ""
        if not pid:
            raise RuntimeError("the core is not running: its --check-services cannot be run")
        exe, cwd = os.readlink("/proc/%s/exe" % pid), os.readlink("/proc/%s/cwd" % pid)
    extra = [] if sdir == "/etc/greybeard-ale/services" else ["--services-unlocked"]   # a copy of the tables is not root's
    r = subprocess.run([exe, "--check-services", sdir] + extra, cwd=cwd, capture_output=True, text=True, timeout=30)
    if r.returncode == 0:
        res["tables"] = [True, "the core accepts the installed service tables"]
    else:
        last = [l for l in (r.stderr + r.stdout).splitlines() if l.strip()][-3:]
        res["tables"] = [False, "the core's --check-services refused the tables (exit %d): %s" % (r.returncode, " | ".join(last)[:300])]
except Exception as e:
    res["tables"] = [False, str(e) if isinstance(e, RuntimeError) else "--check-services could not run (%s)" % type(e).__name__]
try:
    conf = {"s5066-air": "", "appa-tx": "127.0.0.1:3400"}   # the defaults of tools/gale_rx.py
    path = os.path.expanduser("~/.local/share/greybeard-ale/private/rx-sched/gale-rx.conf")
    if os.path.exists(path):
        with open(path, encoding="utf-8", errors="replace") as f:
            for ln in f:
                k, _, v = ln.split("#", 1)[0].partition("=")
                conf[k.strip().lower()] = v.strip()
    if conf["s5066-air"] != "radio":
        res["arq"] = [True, "not used: s5066-air is not radio on this station"]
    else:
        where = conf["appa-tx"]
        end = ":%04X" % int(where.rpartition(":")[2])
        mine = {"0100007F" + end, "00000000" + end, "0" * 32 + end}   # 127.0.0.1, and every address by IPv4 or IPv6
        rows = []
        for name in ("/proc/net/tcp", "/proc/net/tcp6"):
            if os.path.exists(name):
                with open(name) as f:
                    rows += [ln.split() for ln in f][1:]
        if any(r[1] in mine and r[3] == "0A" for r in rows):   # 0A: LISTEN
            res["arq"] = [True, "a program listens on %s, the STANAG 5066 transmitter's port" % where]
        else:
            res["arq"] = [False, "the STANAG 5066 transmitter program of this station does not run (nothing listens on %s). "
                          "No message can go by ARQ. Start the gale-appa-tx service on this station" % where]
except Exception as e:
    res["arq"] = [False, "the STANAG 5066 transmitter settings in gale-rx.conf cannot be read (%s)" % type(e).__name__]
print(json.dumps(res))
'''


def ask(station, port=CORE_PORT, sdir=SERVICES_DIR, core="", on=None):
    """{"api": [ok, why], "tables": [ok, why], "arq": [ok, why]} read from the station, or None and the reason when it cannot be asked."""
    if on is None:
        def on(st, script, argv):
            r = subprocess.run(SSH + [st, "python3 -I - " + " ".join(f"'{a}'" for a in argv)], input=script,
                               capture_output=True, text=True, timeout=ASK_S)
            return r.returncode, r.stdout, r.stderr
    try:
        rc, out, err = on(station, REMOTE, [port, sdir, core])
    except (OSError, subprocess.TimeoutExpired) as ex:
        return None, f"cannot be asked ({type(ex).__name__})"
    if rc != 0:
        return None, f"cannot be asked (exit {rc}: {err.strip()[-120:]})"
    try:
        return json.loads(out.strip().splitlines()[-1]), ""
    except (ValueError, IndexError):
        return None, "cannot be asked (no reading came back)"


def quick(station, **kw):
    """[(check, ok, why)] for the line API, the service tables and the 5066 transmitter program, or (None, reason) when it cannot be asked."""
    got, why = ask(station, **kw)
    if got is None:
        return None, why
    return [("line-api", *got["api"]), ("check-services", *got["tables"]),
            ("arq-transmitter", *got["arq"])], ""


def main(argv=None, on=None, t2=None, out=print):
    ap = argparse.ArgumentParser(prog="prekey_check.py")
    ap.add_argument("--bare-from", default=fs.DEFAULT_BARE)
    ap.add_argument("--quick", action="store_true", help="without the T2 preflight")
    ap.add_argument("--services-dir", default=SERVICES_DIR,
                    help="a copy of the tables on the station to check instead of the installed ones (a proof; not root's)")
    ap.add_argument("--core-port", type=int, default=CORE_PORT, help="the line API port (a closed one proves a stopped core)")
    ap.add_argument("--progress", action="store_true", help="report the current step on stderr")
    ap.add_argument("--station", choices=STATIONS, help="check only this station")
    ap.add_argument("--defer-t2", action="append", choices=STATIONS, default=[],
                    help="leave this station's T2 to its fresh step")
    a = ap.parse_args(argv)
    stations = (a.station,) if a.station else STATIONS

    def progress(step):
        if a.progress:
            print(f"STEP {step}", file=sys.stderr, flush=True)

    mask = fs.Mask()
    sets = env = None
    if not a.quick:
        try:
            progress("reading bare files")
            sets = fs.add_peer_files(fs.read_bare(a.bare_from))
            for st in STATIONS:
                for v, role in fs.mask_pairs(sets, st):
                    mask.add(v, role)
            env = fs.t2_env(sets)
        except (fs.Refused, OSError, ValueError) as ex:
            out(mask(f"REFUSED {ex}"))
            out("prekey: refused; nothing was changed")
            return 2
    def say(s):
        out(mask(s))
    failed, unasked = [], []
    progress("quick checks")
    with concurrent.futures.ThreadPoolExecutor(len(stations)) as pool:
        readings = dict(zip(stations, pool.map(lambda st: quick(st, on=on, port=a.core_port, sdir=a.services_dir), stations)))
    for st in stations:
        rows, why = readings[st]
        if rows is None:
            say(f"FAIL {st} ask: {why}")
            unasked.append(f"{st} ask")
            continue
        core_ok = True
        for check, ok, text in rows:
            if not core_ok and check != "arq-transmitter":
                continue   # the core's checks after a failed one say nothing new
            say(f"{'PASS' if ok else 'FAIL'} {st} {check}: {text}")
            if not ok:
                failed.append(f"{st} {check}")
                core_ok = False
    if not a.quick:
        for st in stations:
            if st in a.defer_t2 or any(f.startswith(st + " ") for f in failed + unasked):
                continue
            tdir = os.path.join(REPO, "local", "prekey", f"{st}-t2")
            lines = []
            argv = t2 or [sys.executable, "-I", os.path.join(REPO, "tools", "agent_walk.py"), "t2", "--preflight-only",
                          "--summary-dir", tdir]
            progress(f"{st} t2")
            rc = fs.run_t2(lines.append, env, tdir, st, REPO, argv, sets=sets)
            say(f"{'PASS' if rc == 0 else 'FAIL'} {st} t2: T2 on {st} alone exit {rc} ({os.path.join(tdir, 'last.txt')})")
            if rc != 0:
                failed.append(f"{st} t2")
                for ln in lines[-8:]:
                    say(f"    {ln}")
    if unasked and not failed:
        say(f"prekey: cannot ask: {', '.join(unasked)}; nothing was changed")
        return 2
    if failed or unasked:
        say(f"prekey: FAIL {', '.join(failed + unasked)}; nothing was changed")
        return 1
    say("prekey: PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
