#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""ale-engine --return-files: a capture's files reach the front end whole and are deleted on
the engine only once acknowledged, however the link is cut. Off-air: a stand-in front end
speaks GALF (src/engine_proto.h) to a real ale-engine; the captures are made-up files with a
capture's name.

  A  the link cut after each file of a capture in turn (no FILE_ACK for it): the next link
     gets the rest, every file arrives once whole (sha256), STEM.done comes last, and nothing
     is left on the engine
  R  a file refused (FILE_ACK not ok): it stays on the engine and comes again
  V  a file of the capture that appears after its list is written (a late verdict) goes too,
     before STEM.done; a verdict job's files go as FILE_VERDICT, its own WAV and sidecar not
  J  a verdict job for a stem the engine also has a capture of: each comes back whole and
     apart, the job's results as FILE_VERDICT, the engine's own capture as FILE_RESULT
  P  a verdict job pending when the engine is killed gets its verdict after the restart
  L  files go only on a link that takes them (FEAT_FILES): a link without it, newer, gets none

  engine_outbox_test.py [BUILD_DIR]

Prints one line per check and "engine_outbox_test: PASS"; exit 0 when every check passes.
"""
import hashlib
import os
import socket
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MAGIC, HELLO, END, ACK, FILE, FILE_ACK = 0x464C4147, 1, 4, 10, 12, 13
FEAT_FILES = 4
STEM = "20231114T221401Z_5010.0kHz"
FILES = {".json": b'{"seconds":1}', ".modems.json": b'{"verdicts":[]}', ".m110a.1.bin": os.urandom(3000),
         ".wav": os.urandom(400000)}


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Front:
    """A front end: HELLO (with features), the probe END, then FILE frames read and kept."""

    def __init__(self, port, features):
        self.s = socket.create_connection(("127.0.0.1", port), timeout=30)
        hello = struct.pack("<III", 1, 3, 1) + struct.pack("<d", 0.0) + (struct.pack("<I", features) if features else b"")
        self.send(HELLO, hello)
        self.send(END, struct.pack("<I", 0))
        self.parts, self.got = {}, {}
        self.order = []
        while True:
            t, p = self.recv()
            if t == ACK:
                break

    def send(self, t, p):
        self.s.sendall(struct.pack("<III", MAGIC, t, len(p)) + p)

    def recv_exact(self, n):
        b = b""
        while len(b) < n:
            c = self.s.recv(n - len(b))
            if not c:
                raise EOFError
            b += c
        return b

    def recv(self):
        m, t, n = struct.unpack("<III", self.recv_exact(12))
        return t, self.recv_exact(n) if n else b""

    def next_file(self, timeout=40):
        """Read frames until a file is whole; returns its name (and keeps it)."""
        self.s.settimeout(timeout)
        while True:
            t, p = self.recv()
            if t != FILE:
                continue
            kind = p[0]
            (ln,) = struct.unpack("<H", p[1:3])
            name = p[3:3 + ln].decode()
            total, off = struct.unpack("<QQ", p[3 + ln:19 + ln])
            last = p[19 + ln]
            q = 20 + ln
            sha = None
            if last:
                sha = p[q:q + 64].decode()
                q += 64
            if off == 0:
                self.parts[name] = b""
            self.parts[name] = self.parts.get(name, b"") + p[q:]
            if last:
                data = self.parts.pop(name)
                assert hashlib.sha256(data).hexdigest() == sha and len(data) == total, name
                self.got[name] = data
                self.order.append(name)
                return kind, name

    def ack(self, kind, name, ok=True):
        b = name.encode()
        self.send(FILE_ACK, bytes([kind]) + struct.pack("<H", len(b)) + b + bytes([1 if ok else 0]))

    def close(self):
        try:
            self.s.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.s.close()


def main():
    build = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "build"
    fails = []

    def check(what, ok):
        print(f"{'ok  ' if ok else 'FAIL'} {what}", flush=True)
        if not ok:
            fails.append(what)

    with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as d:
        def engine(caps):
            port = free_port()
            p = subprocess.Popen([build / "ale-engine", "--listen", f"127.0.0.1:{port}", "--threads", "1",
                                  "--captures", str(caps), "--return-files"],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            for _ in range(100):
                try:
                    socket.create_connection(("127.0.0.1", port), timeout=1).close()
                    break
                except OSError:
                    time.sleep(0.05)
            return p, port

        def put(caps):
            caps.mkdir(parents=True, exist_ok=True)
            for ext, data in FILES.items():
                (caps / (STEM + ext)).write_bytes(data)

        # A: cut after file k (that file not acknowledged), for each k.
        for k in range(len(FILES)):
            caps = Path(d) / f"a{k}"
            put(caps)
            p, port = engine(caps)
            try:
                got = {}
                f = Front(port, FEAT_FILES)
                for i in range(k + 1):
                    kind, name = f.next_file()
                    got[name] = f.got[name]
                    if i < k:
                        f.ack(kind, name)
                f.close()   # the k-th file not acknowledged: the link is cut
                f2 = Front(port, FEAT_FILES)
                try:
                    while True:
                        kind, name = f2.next_file()
                        got[name] = f2.got[name]
                        f2.ack(kind, name)
                        if name == STEM + ".done":
                            break
                except (TimeoutError, socket.timeout, EOFError):
                    print(f"     A{k}: the next link got nothing more within 40 s")
                time.sleep(0.5)
                left = sorted(str(n.relative_to(caps)) for n in caps.rglob("*") if n.is_file())
                f2.close()
                want = {STEM + ext: data for ext, data in FILES.items()}
                ok = all(got.get(n) == v for n, v in want.items()) and STEM + ".done" in got
                check(f"A{k}: cut after file {k + 1}: every file arrived whole, then STEM.done", ok)
                check(f"A{k}: nothing left on the engine ({left})", left == [])
                order = f.order + f2.order
                wavs = [i for i, n in enumerate(order) if n.endswith(".wav")]
                check(f"A{k}: the audio came after the capture's other files",
                      bool(wavs) and all(not n.endswith((".json", ".bin")) for n in order[wavs[-1] + 1:]))
            finally:
                p.terminate()
                p.wait(timeout=20)

        # R: the WAV refused once: it stays, and comes again.
        caps = Path(d) / "r"
        put(caps)
        p, port = engine(caps)
        try:
            f = Front(port, FEAT_FILES)
            refused = kept = False
            seen_wav = 0
            while True:
                kind, name = f.next_file()
                if name.endswith(".wav"):
                    seen_wav += 1
                    if seen_wav == 1:
                        f.ack(kind, name, ok=False)
                        refused = True
                        time.sleep(0.5)
                        kept = (caps / name).exists()
                        continue
                f.ack(kind, name)
                if name == STEM + ".done":
                    break
            f.close()
            check("R: a refused file stays on the engine", refused and kept)
            check(f"R: and comes again ({seen_wav} times)", seen_wav == 2)
            time.sleep(0.5)
            check("R: then nothing is left", not [n for n in caps.rglob("*") if n.is_file()])
        finally:
            p.terminate()
            p.wait(timeout=20)

        # V: a file that appears after the capture's list is written (a late verdict) goes too,
        # before STEM.done; a verdict job's files go as FILE_VERDICT.
        caps = Path(d) / "v"
        put(caps / "jobs")
        (caps / "jobs" / (STEM + ".job")).write_text(STEM + ".wav\n" + STEM + ".json\n")
        p, port = engine(caps)
        try:
            f = Front(port, FEAT_FILES)
            kinds, names = set(), []
            kind, name = f.next_file()
            kinds.add(kind)
            names.append(name)
            (caps / "jobs" / (STEM + ".m110d.1.bin")).write_bytes(b"late")
            f.ack(kind, name)
            while True:
                kind, name = f.next_file()
                kinds.add(kind)
                names.append(name)
                f.ack(kind, name)
                if name == STEM + ".done":
                    break
            f.close()
            check("V: a late file of the capture went before STEM.done",
                  STEM + ".m110d.1.bin" in names and names.index(STEM + ".m110d.1.bin") < names.index(STEM + ".done"))
            check(f"V: a verdict job's files go as FILE_VERDICT ({kinds})", kinds == {2})
            check("V: the job's own WAV and sidecar are not sent back", STEM + ".wav" not in names)
            time.sleep(0.5)
            check("V: nothing left", not [n for n in caps.rglob("*") if n.is_file()])
        except (TimeoutError, socket.timeout, EOFError):
            check("V: the capture came back whole", False)
        finally:
            p.terminate()
            p.wait(timeout=20)

        # J: a verdict job for the station's capture STEM arrives while the engine holds a
        # capture of its own of that very stem, its verdict pending. Each goes back whole and
        # apart: the job's verdict under STEM as FILE_VERDICT, the engine's own capture (its
        # audio included) as FILE_RESULT; nothing of either is deleted unreturned.
        caps = Path(d) / "j"
        caps.mkdir()
        own_wav, own_json = os.urandom(80000), b'{"own":1}'
        (caps / (STEM + ".wav")).write_bytes(own_wav)
        (caps / (STEM + ".json")).write_bytes(own_json)
        hook = Path(d) / "hook.py"
        hook.write_text("import sys\nw = sys.argv[-1]\nopen(w[:-4] + '.modems.json', 'w').write('{\"by\":\"job\"}')\n")
        port = free_port()
        p = subprocess.Popen([build / "ale-engine", "--listen", f"127.0.0.1:{port}", "--threads", "1",
                              "--captures", str(caps), "--return-files", "--on-capture", f"{sys.executable} -I {hook}"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", port), timeout=1).close()
                break
            except OSError:
                time.sleep(0.05)
        try:
            f = Front(port, FEAT_FILES)
            job_wav, job_json = os.urandom(60000), b'{"station":1}'

            def send_job(name, data):
                sha = hashlib.sha256(data).hexdigest()
                b = name.encode()
                f.send(FILE, bytes([1]) + struct.pack("<H", len(b)) + b + struct.pack("<QQ", len(data), 0) + bytes([1])
                       + sha.encode() + data)
                while True:   # its FILE_ACK
                    t, pl = f.recv()
                    if t == FILE_ACK:
                        return pl[-1] == 1
            ok_json = send_job(STEM + ".json", job_json)
            ok_wav = send_job(STEM + ".wav", job_wav)
            got = []
            kind, name = f.next_file()
            got.append((kind, name, f.got[name]))
            f.ack(kind, name)
            while name != STEM + ".done":
                kind, name = f.next_file()
                got.append((kind, name, f.got[name]))
                f.ack(kind, name)
            check("J: the verdict job was taken", ok_json and ok_wav)
            check(f"J: its results come back under STEM as FILE_VERDICT ({[(k, n[-12:]) for k, n, _ in got]})",
                  all(k == 2 for k, _, _ in got) and (2, STEM + ".modems.json", b'{"by":"job"}') in got)
            check("J: the engine's own capture is still there, unreturned",
                  (caps / (STEM + ".wav")).read_bytes() == own_wav and (caps / (STEM + ".json")).read_bytes() == own_json)
            # Its own verdict comes: its capture goes back whole, as FILE_RESULT.
            (caps / (STEM + ".modems.json")).write_bytes(b'{"by":"own"}')
            mine = {}
            while True:
                kind, name = f.next_file()
                mine[name] = (kind, f.got[name])
                f.ack(kind, name)
                if name == STEM + ".done":
                    break
            check("J: the engine's own capture comes back whole, its audio included",
                  mine.get(STEM + ".wav") == (0, own_wav) and mine.get(STEM + ".json") == (0, own_json)
                  and mine.get(STEM + ".modems.json") == (0, b'{"by":"own"}'))
            time.sleep(0.5)
            left = sorted(str(x.relative_to(caps)) for x in caps.rglob("*") if x.is_file())
            check(f"J: nothing left ({left})", left == [])   # .dupmap included: the engine keeps nothing
            f.close()
        except (TimeoutError, socket.timeout, EOFError):
            check("J: both came back", False)
        finally:
            p.terminate()
            p.wait(timeout=20)

        # P: a verdict job whose verdict was pending when the engine stopped (killed while its
        # hook ran) gets its verdict after the restart, and comes back with it.
        caps = Path(d) / "p"
        caps.mkdir()
        slow = Path(d) / "slow.py"
        slow.write_text("import time\ntime.sleep(600)\n")
        fast = Path(d) / "fast.py"
        fast.write_text("import sys\nw = sys.argv[-1]\nopen(w[:-4] + '.modems.json', 'w').write('{\"by\":\"restart\"}')\n")

        def engine_hook(hook):
            port = free_port()
            pr = subprocess.Popen([build / "ale-engine", "--listen", f"127.0.0.1:{port}", "--threads", "1",
                                   "--captures", str(caps), "--return-files", "--on-capture",
                                   f"{sys.executable} -I {hook}"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            for _ in range(100):
                try:
                    socket.create_connection(("127.0.0.1", port), timeout=1).close()
                    break
                except OSError:
                    time.sleep(0.05)
            return pr, port

        p, port = engine_hook(slow)
        try:
            f = Front(port, 0)
            for name, data in ((STEM + ".json", b'{"station":1}'), (STEM + ".wav", os.urandom(40000))):
                sha = hashlib.sha256(data).hexdigest()
                b = name.encode()
                f.send(FILE, bytes([1]) + struct.pack("<H", len(b)) + b + struct.pack("<QQ", len(data), 0) + bytes([1])
                       + sha.encode() + data)
                while f.recv()[0] != FILE_ACK:
                    pass
            f.close()
            time.sleep(1.0)   # the slow hook is running
        finally:
            p.kill()          # a stop with the verdict pending (the hook's own group is killed below)
            p.wait(timeout=20)
            subprocess.run(["pkill", "-f", str(slow)])
        (caps / "jobs" / (STEM + ".m110a.1.bin")).write_bytes(b"partial")  # what the killed run left
        p, port = engine_hook(fast)
        try:
            f = Front(port, FEAT_FILES)
            got = {}
            try:
                while True:
                    kind, name = f.next_file(timeout=60)
                    got[name] = f.got[name]
                    f.ack(kind, name)
                    if name == STEM + ".done":
                        break
            except (TimeoutError, socket.timeout, EOFError):
                pass
            f.close()
            check("P: a job pending at a stop gets its verdict after the restart",
                  got.get(STEM + ".modems.json") == b'{"by":"restart"}')
            check("P: the killed run's partial payload is not sent back", STEM + ".m110a.1.bin" not in got)
        finally:
            p.terminate()
            p.wait(timeout=20)

        # S: the station's engine (no --return-files) takes no verdict jobs: no jobs/ in its captures.
        caps = Path(d) / "s"
        caps.mkdir()
        port = free_port()
        pr = subprocess.Popen([build / "ale-engine", "--listen", f"127.0.0.1:{port}", "--threads", "1",
                               "--captures", str(caps)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(1.0)
        pr.terminate()
        pr.wait(timeout=20)
        check("S: a station engine makes no jobs/ directory", not (caps / "jobs").exists())

        # M: an engine with no hook leaves a verdict mark an earlier run left: the capture
        # still owes its verdict, so it stays (it is not sent back without one), mark and all.
        # N: such an engine refuses a verdict job (FILE_ACK not ok), so the station keeps it.
        caps = Path(d) / "m"
        put(caps)
        (caps / (STEM + ".modems.json")).unlink()
        (caps / f".{STEM}.pending").write_bytes(b"")
        p, port = engine(caps)   # --return-files, no --on-capture
        try:
            f = Front(port, FEAT_FILES)
            names = []
            try:
                while True:
                    kind, name = f.next_file(timeout=8)
                    names.append(name)
                    f.ack(kind, name)
            except (TimeoutError, socket.timeout, EOFError):
                pass
            check(f"M: with no hook, a capture marked by an earlier run stays, unsent ({names})",
                  names == [] and (caps / (STEM + ".wav")).exists() and (caps / f".{STEM}.pending").exists())
            job = Path(d) / "njob"
            data = b'{"station":1}'
            b_ = (STEM[:-3] + "1kHz.json").encode()   # another stem: the job is the station's
            sha = hashlib.sha256(data).hexdigest()
            f.send(FILE, bytes([1]) + struct.pack("<H", len(b_)) + b_ + struct.pack("<QQ", len(data), 0) + bytes([1])
                   + sha.encode() + data)
            f.s.settimeout(10)
            ok = None
            try:
                while ok is None:
                    t, pl = f.recv()
                    if t == FILE_ACK:
                        ok = pl[-1] == 1
            except (TimeoutError, socket.timeout, EOFError):
                pass
            check(f"N: with no hook, a verdict job is refused (ack {ok})", ok is False)
            check("N: nothing of the job is kept", not (caps / "jobs").exists() or not any((caps / "jobs").iterdir()))
            f.close()
        finally:
            p.terminate()
            p.wait(timeout=20)

        # Q: on an engine with no hook (deploy_engine.sh --no-modems), a mark older than the
        # stale limit (2 h) no longer holds its capture: it comes back without a verdict and
        # the mark goes. O: a verdict job's lone sidecar (its WAV never came) older than that
        # is removed; a fresh one is left for its WAV.
        caps = Path(d) / "q"
        put(caps)
        (caps / (STEM + ".modems.json")).unlink()
        old = time.time() - 3 * 3600
        mark = caps / f".{STEM}.pending"
        mark.write_bytes(b"")
        os.utime(mark, (old, old))
        (caps / "jobs").mkdir()
        lone, fresh = caps / "jobs" / (STEM[:-3] + "1kHz.json"), caps / "jobs" / (STEM[:-3] + "2kHz.json")
        lone.write_bytes(b"{}")
        os.utime(lone, (old, old))
        fresh.write_bytes(b"{}")
        p, port = engine(caps)
        try:
            f = Front(port, FEAT_FILES)
            names = []
            try:
                while True:
                    kind, name = f.next_file(timeout=30)
                    names.append(name)
                    f.ack(kind, name)
                    if name == STEM + ".done":
                        break
            except (TimeoutError, socket.timeout, EOFError):
                pass
            f.close()
            time.sleep(1)
            check(f"Q: with no hook, a capture whose mark is stale comes back ({names})",
                  STEM + ".wav" in names and STEM + ".done" in names and not mark.exists())
            check("O: a verdict job's stale lone sidecar is removed, a fresh one kept",
                  not lone.exists() and fresh.exists())
        finally:
            p.terminate()
            p.wait(timeout=20)

        # L: a newer link without FEAT_FILES gets no files; the older one that takes them does.
        caps = Path(d) / "l"
        caps.mkdir()
        p, port = engine(caps)
        try:
            a = Front(port, FEAT_FILES)
            b = Front(port, 0)
            put(caps)
            kind, name = a.next_file()
            a.ack(kind, name)
            b.s.settimeout(1.0)
            got_b = False
            try:
                while True:
                    t, _ = b.recv()
                    got_b = got_b or t == FILE
            except (socket.timeout, OSError, EOFError):
                pass
            check("L: files go on the link that takes them", bool(name))
            check("L: a link without FEAT_FILES gets none", not got_b)
            a.close()
            b.close()
        finally:
            p.terminate()
            p.wait(timeout=20)

    print("engine_outbox_test:", "PASS" if not fails else f"FAIL ({len(fails)})")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
