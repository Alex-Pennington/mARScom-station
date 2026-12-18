#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Decode routing end to end (docs/decode-routing.md): the station decodes first, an overflow
engine takes new visits while the station is behind, nothing is lost. Off-air.

A replay of five handshake transmissions (22 words each, 110 in all; test-only frequencies)
runs through ale-scan in real time with two ale-engines on 127.0.0.1: the station's own
(--engine, --tag station) and the overflow engine (--overflow-engine, behind a stand-in for
the ssh link that can be cut). --pace slows an engine down, standing in for a loaded host.
Routing thresholds are scaled down so a 77 s replay shows what hours on air would.

  R  routing and hysteresis: the station at 0.4 x real time, the overflow engine at full
     speed. New visits go to the overflow engine after the backlog stays over the hand-off
     threshold for its sustain time, and come back after it stays under the return threshold
     for its sustain time; one log line per change, none sooner than the sustain allows.
  L  the link to the overflow engine cut at 30 s, mid-visit, for 15 s: the visit in hand goes
     on at the station, what the overflow engine had not finished is spooled and drained;
     every word once.
  S  spool and drain, no overflow engine: the station at 0.25 x real time and a hard limit of
     4 s; visits past it are spooled (the spool directory cannot be created, so the fallback
     takes it) and drained at the end; the spool is empty after.
  (F and O cut visits at 14 s for several captures; where the cuts fall depends on the
  holds, so they check every word but a few at the cuts, and none twice.)
  F  results back: the station's engine is not there, so the visits go to the overflow
     engine, which records the net channel (--captures, --return-files) and runs a stand-in
     verdict hook. The captures, their sidecars and verdicts land in the station's results
     directory with STEM.done consumed, and nothing is left on the overflow engine.
  O  verdicts handed over: the station's engine records, its hook is slow and
     --offload-after small, so closed captures are marked; the scanner ships them to the
     overflow engine, whose verdicts come back. No marker is left, every capture has a
     verdict, nothing is left on the overflow engine.
  N  no overflow engine configured: one "no overflow engine" line, no routing, every word.

Every case: every word of a local-only run of the same replay comes out exactly once (same
channel, same word, within 0.1 s) and no word besides. All decoding uses --offsets 0, so
every decoder finds the same words. Visits are decided on their engine's timeline
(--engine-lag-cap 1000): with the default 5 s, a visit on an engine that trails ends on the
radio's time and can split a call at its end, which loses the word cut in two whichever
engine decodes it (ale-scan's usage), and is not what these cases test.

  decode_route_test.py [BUILD_DIR] [VECTORS_DIR] [--only R,L,...]

Exit 0 when every check passes, 1 otherwise. About ten minutes (six real-time runs); run it
on a host with spare cores (nice 19 on saga, or a DigitalOcean host).
"""
import importlib.util
import json
import os
import re
import signal
import struct
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("ert", ROOT / "tests" / "engine_reconnect_test.py")
ert = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ert)
RATE, CENTER_KHZ, DIAL_KHZ, SECS, STARTS, T0 = ert.RATE, ert.CENTER_KHZ, ert.DIAL_KHZ, ert.SECS, ert.STARTS, ert.T0
words, compare, free_port = ert.words, ert.compare, ert.free_port

HOOK = """import json, sys, time
wav = sys.argv[-1]
time.sleep(float(sys.argv[2]))
open(wav[:-4] + ".modems.json", "w").write(json.dumps({"by": sys.argv[1], "verdicts": []}))
"""


class Cuttable:
    """A stand-in for the ssh link: passes connections to the engine; cut() closes every
    connection and refuses new ones until heal()."""

    def __init__(self, engine_port):
        self.engine_port, self.down, self.socks = engine_port, False, []
        self.lock = threading.Lock()
        self.ls = socket.socket()
        self.ls.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.ls.bind(("127.0.0.1", 0))
        self.ls.listen(8)
        self.port = self.ls.getsockname()[1]
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        while True:
            try:
                c, _ = self.ls.accept()
            except OSError:
                return
            if self.down:
                c.close()
                continue
            try:
                e = socket.create_connection(("127.0.0.1", self.engine_port), timeout=2)
                e.settimeout(None)
            except OSError:
                c.close()
                continue
            with self.lock:
                self.socks += [c, e]
            threading.Thread(target=ert.Tunnel.pump, args=(c, e), daemon=True).start()
            threading.Thread(target=ert.Tunnel.pump, args=(e, c), daemon=True).start()

    def cut(self):
        self.down = True
        with self.lock:
            for s in self.socks:
                try:
                    s.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
            self.socks = []

    def heal(self):
        self.down = False

    def close(self):
        self.ls.close()


class Engine:
    def __init__(self, build, tag, args=(), log=None):
        self.port = free_port()
        self.log = open(log, "w") if log else subprocess.DEVNULL
        self.p = subprocess.Popen([build / "ale-engine", "--listen", f"127.0.0.1:{self.port}", "--threads", "1",
                                   "--tag", tag, *args], stdout=subprocess.DEVNULL, stderr=self.log)
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", self.port), timeout=1).close()
                return
            except OSError:
                time.sleep(0.05)

    def stop(self):
        if self.p.poll() is None:
            self.p.send_signal(signal.SIGTERM)
            try:
                self.p.wait(timeout=30)
            except subprocess.TimeoutExpired:
                self.p.kill()
                self.p.wait()


def scan(build, iq, plan, args, events=(), timeout=SECS + 700, holder=None):
    t_start = time.monotonic()
    p = subprocess.Popen([build / "ale-scan", "--plan", plan, "--wwv-dir", Path(plan).parent / "wwv", "--replay", f"{CENTER_KHZ * 1000}={iq}",
                          "--replay-realtime", "--cycles", "0", "--offsets", "0", "--threads", "2",
                          "--engine-lag-cap", "1000", *args],
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if holder is not None:
        holder["p"] = p
    out = {}
    rd = [threading.Thread(target=lambda k, f: out.__setitem__(k, f.read()), args=(k, f), daemon=True)
          for k, f in (("stdout", p.stdout), ("stderr", p.stderr))]
    for r in rd:
        r.start()
    for at, f in events:
        time.sleep(max(0.0, at - (time.monotonic() - t_start)))
        f()
    try:
        p.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        p.kill()
        p.wait()
    for r in rd:
        r.join()
    return words(out["stdout"]), out["stderr"], p.returncode


def main():
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("build", nargs="?", default=str(ROOT / "build"))
    ap.add_argument("vectors", nargs="?", default=str(ROOT / "sources" / "external" / "wave-owl__ale-core" / "vectors"))
    ap.add_argument("--only", default="", help="cases to run, e.g. R,S (default: all)")
    a = ap.parse_args()
    build, vdir = Path(a.build).resolve(), Path(a.vectors)
    if not vdir.exists() and not (ROOT / "sources").exists():  # the public tree has no sources/
        print("decode_route_test: NOT RUN: sources/ not present (the wave-owl vectors are under it)")
        return 2
    only = set(a.only.split(",")) if a.only else None
    fails = []

    def check(what, ok):
        print(f"{'ok  ' if ok else 'FAIL'} {what}", flush=True)
        if not ok:
            fails.append(what)

    def want(c):
        return only is None or c in only

    def no_doubles(name, got):
        """No word twice (same channel, same word, within 0.1 s)."""
        n = 0
        for i, g in enumerate(got):
            n += any(h["khz"] == g["khz"] and h["word"] == g["word"] and abs(h["unix"] - g["unix"]) < 0.1
                     for h in got[i + 1:])
        check(f"{name}: no word printed twice ({n})", n == 0)

    def every_word(name, ref, got, log):
        missing, extra = compare(ref, got)
        tags = {}
        for g in got:
            tags[g["engine"]] = tags.get(g["engine"], 0) + 1
        print(f"     {name}: {len(got)} words {tags}")
        check(f"{name}: every reference word delivered (missing {len(missing)})", not missing)
        check(f"{name}: no word doubled or extra ({len(extra)})", not extra)
        for g in missing + extra:
            print(f"       {'missing' if g in missing else 'extra  '} {g['unix'] - T0:7.3f} {g['word']} {g['engine']}")
        if missing or extra:
            print("\n".join("       | " + l for l in log.splitlines() if "route" in l or "spool" in l or "engine" in l))
        return tags

    with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as d:
        d = Path(d)
        iq, plan, hplan = d / "x.cs16", d / "x.plan", d / "held.plan"
        sig = [f"{vdir / 'handshake.wav'}:{DIAL_KHZ}:-30:{s}" for s in STARTS]
        subprocess.run([sys.executable, "-I", str(ROOT / "tests" / "make_iq.py"), str(iq), "--rate", str(RATE),
                        "--center-khz", str(CENTER_KHZ), "--secs", str(SECS), *sig],
                       capture_output=True, text=True, check=True)
        plan.write_text(f"rate {RATE}\nbw_khz 60\ndwell 3\nwindow {CENTER_KHZ * 1000} {DIAL_KHZ * 1000}\n")
        hplan.write_text(f"rate {RATE}\nbw_khz 60\ndwell 12\nrecord {DIAL_KHZ * 1000}:NET\n"
                         f"window {CENTER_KHZ * 1000} {DIAL_KHZ * 1000}\n")
        hook = d / "hook.py"
        hook.write_text(HOOK)
        r = subprocess.run([build / "ale-scan", "--plan", plan, "--wwv-dir", Path(plan).parent / "wwv", "--replay", f"{CENTER_KHZ * 1000}={iq}",
                            "--cycles", "0", "--offsets", "0", "--threads", "2"], capture_output=True, text=True)
        ref = words(r.stdout)
        check(f"local-only reference run: {len(ref)} of {22 * len(STARTS)} words", len(ref) == 22 * len(STARTS))
        # F and O: the net plan, a visit at most 14 s (several captures); its own reference,
        # since a visit cut at 14 s can cut a call.
        r = subprocess.run([build / "ale-scan", "--plan", hplan, "--wwv-dir", Path(hplan).parent / "wwv", "--replay", f"{CENTER_KHZ * 1000}={iq}",
                            "--cycles", "0", "--offsets", "0", "--threads", "2", "--max-hold-secs", "14"],
                           capture_output=True, text=True)
        ref14 = words(r.stdout)
        check(f"local-only reference run, visits of at most 14 s: {len(ref14)} words", len(ref14) >= 100)
        small = ["--route-hand-off", "3", "--route-hand-off-sustain", "4", "--route-return", "1",
                 "--route-return-sustain", "6"]

        if want("R"):
            name = "R: routing and hysteresis"
            st = Engine(build, "station", ["--pace", "0.4"])
            ov = Engine(build, "remote")
            link = Cuttable(ov.port)
            got, log, rc = scan(build, iq, plan, ["--engine", f"127.0.0.1:{st.port}",
                                                  "--overflow-engine", f"127.0.0.1:{link.port}", *small,
                                                  "--route-hard", "1000"])
            st.stop(), ov.stop(), link.close()
            check(f"{name}: ale-scan exit 0 ({rc})", rc == 0)
            tags = every_word(name, ref, got, log)
            check(f"{name}: words from both engines", tags.get("station", 0) > 0 and tags.get("remote", 0) > 0)
            ch = [l for l in log.splitlines() if "route: OVERFLOW" in l or "route: RETURN" in l]
            print("\n".join("       | " + l for l in ch))
            alt = all(("OVERFLOW" in a) != ("OVERFLOW" in b) for a, b in zip(ch, ch[1:]))
            check(f"{name}: hand-offs and returns alternate, one line each ({len(ch)})",
                  len(ch) >= 1 and "OVERFLOW" in ch[0] and alt)
            check(f"{name}: each hand-off names its measurement", all(re.search(r"backlog [0-9.]+ s [<>]", l) for l in ch))
            check(f"{name}: the station's own words come before the first hand-off",
                  any(g["engine"] == "station" for g in got[:5]))

        if want("L"):
            name = "L: link to the overflow engine cut mid-visit"
            st = Engine(build, "station", ["--pace", "0.4"])
            ov = Engine(build, "remote", ["--pace", "0.7"])
            link = Cuttable(ov.port)
            got, log, rc = scan(build, iq, plan, ["--engine", f"127.0.0.1:{st.port}",
                                                  "--overflow-engine", f"127.0.0.1:{link.port}", *small,
                                                  "--route-hard", "1000", "--spool", str(d / "spoolL")],
                                events=[(30, link.cut), (45, link.heal)])
            st.stop(), ov.stop(), link.close()
            check(f"{name}: ale-scan exit 0 ({rc})", rc == 0)
            every_word(name, ref, got, log)
            check(f"{name}: the loss was seen", "overflow engine" in log and "connection lost" in log)
            check(f"{name}: the overflow engine was in use before the cut", "route: OVERFLOW" in log)
            check(f"{name}: the spool is empty at the end", not list((d / "spoolL").glob("*.galf*")))

        if want("S"):
            name = "S: spool and drain, no overflow engine"
            st = Engine(build, "station", ["--pace", "0.25"])
            blocker = d / "notadir"
            blocker.write_text("")
            got, log, rc = scan(build, iq, plan, ["--engine", f"127.0.0.1:{st.port}", "--route-hard", "4",
                                                  "--route-hand-off", "3", "--route-return", "1",
                                                  "--spool", str(blocker / "spool"), "--spool-fallback", str(d / "spoolfb")])
            st.stop()
            check(f"{name}: ale-scan exit 0 ({rc})", rc == 0)
            tags = every_word(name, ref, got, log)
            check(f"{name}: every word from the station: its engine, or ale-scan's decoders on a spooled visit",
                  set(tags) <= {"station", "local"})
            n = len(re.findall(r"spooled \(job|is spooled \(job", log))
            check(f"{name}: visits were spooled ({n})", n > 0)
            check(f"{name}: the fallback took the spool", "spooling to " + str(d / "spoolfb") in log)
            done = len(re.findall(r"spool: job \S+ done", log))
            check(f"{name}: every spooled job drained ({done} of {n})", done >= n > 0)
            check(f"{name}: the spool is empty at the end", not list((d / "spoolfb").glob("*.galf*")))

        if want("F"):
            name = "F: results back from the overflow engine"
            far, res = d / "far", d / "results"
            ov = Engine(build, "remote", ["--captures", str(far), "--return-files",
                                          "--on-capture", f"{sys.executable} -I {hook} remote 0"])
            link = Cuttable(ov.port)
            got, log, rc = scan(build, iq, hplan, ["--engine", f"127.0.0.1:{free_port()}",
                                                   "--overflow-engine", f"127.0.0.1:{link.port}",
                                                   "--results", str(res), "--results-fallback", str(d / "resfb"),
                                                   "--max-hold-secs", "14"])
            ov.stop(), link.close()
            check(f"{name}: ale-scan exit 0 ({rc})", rc == 0)
            # Visits cut at 14 s fall where the holds put them, which differ from the reference's
            # by a word or two at each cut: every word but those, and none twice.
            missing, _ = compare(ref14, got)
            check(f"{name}: all but a few reference words at visit cuts ({len(missing)} missing)", len(missing) <= 3)
            no_doubles(name, got)
            caps = sorted(res.glob("*.wav"))
            ok = bool(caps) and all((c.with_suffix(".json")).exists() and Path(str(c)[:-4] + ".modems.json").exists()
                                    for c in caps)
            check(f"{name}: {len(caps)} capture(s) back with sidecar and verdict", ok and len(caps) >= 3)
            check(f"{name}: no STEM.done or .part left in the results", not list(res.glob("*.done")) and
                  not list(res.glob(".*.part")))
            left = [str(p.relative_to(far)) for p in far.rglob("*") if p.is_file()] if far.exists() else []  # files: jobs/ may stay, empty
            check(f"{name}: nothing left on the overflow engine ({left})", not left)
            wavs_ok = all(c.stat().st_size > 44 + 16000 for c in caps)
            check(f"{name}: the captures hold audio", wavs_ok)

        if want("O"):
            name = "O: verdicts handed to the overflow engine"
            far, res = d / "farO", d / "resO"
            st = Engine(build, "station", ["--captures", str(res), "--offload-after", "0.5",
                                           "--on-capture", f"{sys.executable} -I {hook} station 25"],
                        log=d / "stO.log")
            ov = Engine(build, "remote", ["--captures", str(far), "--return-files",
                                          "--on-capture", f"{sys.executable} -I {hook} remote 0"], log=d / "ovO.log")
            link = Cuttable(ov.port)
            got, log, rc = scan(build, iq, hplan, ["--engine", f"127.0.0.1:{st.port}",
                                                   "--overflow-engine", f"127.0.0.1:{link.port}",
                                                   "--results", str(res), "--max-hold-secs", "14"])
            # The station's hook takes back what was not shipped: give it time to finish.
            for _ in range(240):
                if all(Path(str(c)[:-4] + ".modems.json").exists() for c in res.glob("*.wav")):
                    break
                time.sleep(0.5)
            st.stop(), ov.stop(), link.close()
            check(f"{name}: ale-scan exit 0 ({rc})", rc == 0)
            # Visits cut at 14 s fall where the holds put them, which differ from the reference's
            # by a word or two at each cut: every word but those, and none twice.
            missing, _ = compare(ref14, got)
            check(f"{name}: all but a few reference words at visit cuts ({len(missing)} missing)", len(missing) <= 3)
            no_doubles(name, got)
            caps = sorted(res.glob("*.wav"))
            by = {}
            for c in caps:
                v = Path(str(c)[:-4] + ".modems.json")
                k = json.loads(v.read_text())["by"] if v.exists() else "none"
                by[k] = by.get(k, 0) + 1
            print(f"     {name}: {len(caps)} capture(s), verdicts by {by}")
            print("\n".join("       | " + l for l in log.splitlines() if "verdicts:" in l or "results" in l))
            for n in ("stO.log", "ovO.log"):
                print("\n".join(f"       {n} | " + l for l in (d / n).read_text().splitlines()
                                 if "hook" in l or "offload" in l or "verdict" in l or "returned" in l))
            check(f"{name}: some verdicts came from the overflow engine", by.get("remote", 0) > 0)
            check(f"{name}: every capture has a verdict", by.get("none", 0) == 0 and caps)
            check(f"{name}: no marker left", not [p for p in res.glob("*") if ".offload" in p.name or p.suffix == ".done"])
            left = [str(p.relative_to(far)) for p in far.rglob("*") if p.is_file()] if far.exists() else []  # files: jobs/ may stay, empty
            check(f"{name}: nothing left on the overflow engine ({left})", not left)

        if want("W"):
            # Blocker 2: stopped with spool jobs left, then a second run drains them. Words the
            # first run printed live (its decoders on spooled visits) are not printed again.
            name = "W: words once across a restart with jobs left"
            sp = d / "spoolW"
            st = Engine(build, "station", ["--pace", "0.15"])
            holder = {}
            got1, log1, rc1 = scan(build, iq, plan, ["--engine", f"127.0.0.1:{st.port}", "--route-hard", "2",
                                                     "--route-hand-off", "1.5", "--route-return", "1", "--spool", str(sp)],
                                   events=[(45, lambda: holder["p"].send_signal(signal.SIGTERM))], holder=holder)
            st.stop()
            left = len(list(sp.glob("*.galf")))
            check(f"{name}: the first run left spool jobs ({left})", left > 0)
            quiet = d / "quiet.cs16"
            subprocess.run([sys.executable, "-I", str(ROOT / "tests" / "make_iq.py"), str(quiet), "--rate", str(RATE),
                            "--center-khz", str(CENTER_KHZ), "--secs", "8"], capture_output=True, text=True, check=True)
            st2 = Engine(build, "station")
            got2, log2, rc2 = scan(build, quiet, plan, ["--engine", f"127.0.0.1:{st2.port}", "--spool", str(sp)])
            st2.stop()
            check(f"{name}: the second run drained them all", not list(sp.glob("*.galf")))
            got = got1 + got2
            no_doubles(name, got)
            missing, _ = compare([r for r in ref if r["unix"] - T0 < 40], got)
            check(f"{name}: the words before the stop all came out ({len(missing)} missing)", len(missing) <= 1)

        if want("B"):
            # Blocker 3: an empty job is removed at start; a job the engine refuses is set aside.
            name = "B: an empty job and a refused job"
            sp = d / "spoolB"
            sp.mkdir()
            (sp / "j0000000000001-v1.p00.galf").write_bytes(b"")
            bad = struct.pack("<Q", 1) + struct.pack("<III", 0x464C4147, 2, 4) + struct.pack("<I", 7)  # VISIT, cut short
            (sp / "j0000000000002-v7.p00.galf").write_bytes(bad)
            st = Engine(build, "station")
            got, log, rc = scan(build, iq, plan, ["--engine", f"127.0.0.1:{st.port}", "--spool", str(sp)])
            st.stop()
            check(f"{name}: ale-scan exit 0 ({rc})", rc == 0)
            check(f"{name}: the empty job removed at start", "1 job(s) with no visit in them removed" in log)
            check(f"{name}: the refused job set aside in bad/", (sp / "bad" / "j0000000000002-v7.p00.galf").exists()
                  and "set aside in bad/" in log)
            check(f"{name}: nothing waits in the spool", not list(sp.glob("*.galf")))
            every_word(name, ref, got, log)

        if want("T"):
            # Blocker 4: a slot boundary (--stop-at) with a verdict the overflow engine never
            # answers: the run ends at once, the verdict left handed over for the next run.
            name = "T: a slot boundary with a verdict unanswered"
            far, res = d / "farT", d / "resT"
            st = Engine(build, "station", ["--captures", str(res), "--offload-after", "0.5",
                                           "--on-capture", f"{sys.executable} -I {hook} station 25"])
            ov = Engine(build, "remote", ["--captures", str(far), "--return-files",
                                          "--on-capture", f"{sys.executable} -I {hook} remote 600"])
            link = Cuttable(ov.port)
            t0 = time.monotonic()
            got, log, rc = scan(build, iq, hplan, ["--engine", f"127.0.0.1:{st.port}",
                                                   "--overflow-engine", f"127.0.0.1:{link.port}",
                                                   "--results", str(res), "--max-hold-secs", "14",
                                                   "--stop-at", str(T0 + 50)])
            took = time.monotonic() - t0
            st.stop(), ov.stop(), link.close()
            check(f"{name}: ale-scan exit 0 ({rc})", rc == 0)
            check(f"{name}: a verdict was handed over", "handed to the overflow engine" in log)
            check(f"{name}: the run ended within 20 s of the boundary ({took:.0f} s for 50 s)", took < 70)

        if want("N"):
            name = "N: no overflow engine configured"
            st = Engine(build, "station")
            got, log, rc = scan(build, iq, plan, ["--engine", f"127.0.0.1:{st.port}", "--spool", str(d / "spoolN")])
            st.stop()
            check(f"{name}: ale-scan exit 0 ({rc})", rc == 0)
            tags = every_word(name, ref, got, log)
            check(f"{name}: one line says there is no overflow engine", log.count("no overflow engine") == 1)
            check(f"{name}: no routing", "route: OVERFLOW" not in log)
            check(f"{name}: every word from the station's engine", set(tags) == {"station"})

    print("decode_route_test:", "PASS" if not fails else f"FAIL ({len(fails)})")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
