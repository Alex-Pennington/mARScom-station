# SPDX-License-Identifier: GPL-3.0-or-later
"""Real faults against the ownership prototype: two worker accounts, one controller, real mounts.

For a DISPOSABLE virtual machine only (the bigbrain-queue CI workflow). It creates accounts,
loop devices and mounts under BBQ_BASE with passwordless sudo and sends SIGKILL to the two
accounts it created. It refuses to run unless BBQ_DISPOSABLE=1.

Only the controller clock is simulated, to reach the 75-minute lease expiry. Processes, kills,
full filesystems and unmounts are real. A Python audit hook holds a controller process at a
named step so that a fault lands there; it changes no behavior.
"""
import collections
import errno
import glob
import hashlib
import json
import multiprocessing as mp
import os
from pathlib import Path
import platform
import random
import shutil
import signal
import subprocess
import sys
import time
import unittest
import wave

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import bigbrain_queue as bq

BASE = Path(os.environ.get("BBQ_BASE", "/srv/bbq"))
OPT = BASE / "opt"
WORKERS = ("bbw1", "bbw2")
IDENTITY = "9" * 64
UTC = "2026-01-01T00:00:00Z"
ROUNDS = int(os.environ.get("BBQ_ROUNDS", "100"))
CRASHES = int(os.environ.get("BBQ_CRASHES", "25"))
FORMATS = os.environ.get("BBQ_FORMATS", "wav flac").split()
STUB_PROFILE = {"name": "bigbrain-v3", "test": True, "flags": {"m110d-max-message-s": 610}}
POINTS = ("copy", "intent", "renamed")
counts = collections.Counter()
measured = []
last = [time.monotonic()]


def done(name, n=1):
    """Count one finished case and say so at once, with the time it took."""
    counts[name] += n
    now = time.monotonic()
    print(f"CASE {time.strftime('%H:%M:%SZ', time.gmtime())} +{now - last[0]:.1f}s #{counts[name]} {name}", flush=True)
    last[0] = now


def sudo(*args, check=True, **kw):
    return subprocess.run(["sudo", "-n", *map(str, args)], check=check, capture_output=True, text=True, **kw)


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def as_user(user, *args):
    return ["sudo", "-n", "-u", user, "/usr/bin/env", "-i", "PATH=/usr/bin:/bin", "OMP_NUM_THREADS=1",
            "OPENBLAS_NUM_THREADS=1", *map(str, args)]


def scratch(user):
    return BASE / user / "scratch"


def processes(user):
    return subprocess.run(["pgrep", "-u", user], capture_output=True, text=True).stdout.split()


def reap(user):
    sudo("pkill", "-KILL", "-u", user, check=False)
    deadline = time.monotonic() + 10
    while processes(user):
        assert time.monotonic() < deadline, "worker processes survived SIGKILL"
        time.sleep(.02)


def setUpModule():
    if os.environ.get("BBQ_DISPOSABLE") != "1":
        raise unittest.SkipTest("set BBQ_DISPOSABLE=1 on a disposable virtual machine only")
    os.umask(0o077)
    sudo("install", "-d", "-m", "0755", BASE, OPT)
    sudo("install", "-d", "-m", "0700", "-o", os.getuid(), "-g", os.getgid(), BASE / "controller")
    for user in WORKERS:
        if subprocess.run(["id", user], capture_output=True).returncode:
            sudo("useradd", "--system", "--no-create-home", "--shell", "/usr/sbin/nologin", user)
        sudo("install", "-d", "-m", "0755", BASE / user)
        sudo("install", "-d", scratch(user))
        sudo("mount", "-t", "tmpfs", "-o", f"size=512m,mode=0700,uid={user},gid={user}", "tmpfs", scratch(user))
    sudo("cp", "-r", Path(os.environ["BIGBRAIN_RUNTIME"]).resolve() / "tools", OPT / "tools")
    sudo("cp", "-rL", Path(os.environ["BIGBRAIN_BIN"]).resolve(), OPT / "bin")
    sudo("cp", HERE / "bigbrain_stub_worker.py", OPT / "stub.py")
    sudo("chmod", "-R", "a+rX,go-w", OPT)


def tearDownModule():
    for user in WORKERS:
        reap(user)
        sudo("umount", "-l", scratch(user), check=False)
    report = dict(machine=platform.machine(), counts=dict(sorted(counts.items())), measured=measured)
    print("\nSUMMARY " + json.dumps(report, sort_keys=True))
    if os.environ.get("BBQ_OUT"):
        Path(os.environ["BBQ_OUT"]).write_text(json.dumps(report, indent=1, sort_keys=True) + "\n")


class Store:
    """An ext4 filesystem on its own loop device, so it can leave and come back with its contents."""

    def __init__(self, image, mib):
        with image.open("wb") as stream:
            stream.truncate(mib << 20)
        subprocess.run(["/usr/sbin/mkfs.ext4", "-q", "-F", "-m", "0", image], check=True)
        self.device = sudo("losetup", "-f", "--show", image).stdout.strip()

    def mount(self, at, fresh=False):
        sudo("mount", self.device, at)
        if fresh:
            sudo("chown", f"{os.getuid()}:{os.getgid()}", at)
            sudo("chmod", "0700", at)
            sudo("rmdir", at / "lost+found")
            (at / ".store-id").write_text(IDENTITY + "\n")

    def close(self):
        sudo("losetup", "-d", self.device, check=False)


class Rig:
    """One controller: private ledger, private archive on its own filesystem, a settable clock."""

    def __init__(self, case, profile=STUB_PROFILE, mib=64):
        counts["rigs"] += 1
        self.case, self.profile, self.now = case, profile, 100
        self.home = BASE / "controller" / f"rig{counts['rigs']}-{os.getpid()}"
        self.ledger, self.archive = self.home / "ledger", self.home / "archive"
        for path in (self.home, self.ledger, self.archive):
            path.mkdir(mode=0o700)
        self.store = Store(self.home / "archive.img", mib)
        case.addCleanup(self.store.close)
        case.addCleanup(sudo, "umount", "-l", self.archive, check=False)
        self.store.mount(self.archive, fresh=True)
        self.args = (self.ledger, self.archive, IDENTITY, bq.digest(profile))
        self.originals, self.serial = {}, 0
        self.q = bq.Queue(*self.args, create=True, clock=lambda: self.now)
        case.addCleanup(lambda: self.q.close())

    def restart(self):
        self.q.close()
        self.q = bq.Queue(*self.args, clock=lambda: self.now)

    def row(self, key):
        return dict(self.q.db.execute("SELECT * FROM jobs WHERE id=?", (key,)).fetchone())

    def add(self, src, job, context):
        key = self.q.submit(job, context, src, closed=True)
        self.originals[key] = (src, sha(src))
        return key

    def stub_job(self):
        """A unique one-second input and its immutable description."""
        self.serial += 1
        src = self.home / f"source{self.serial}.wav"
        with wave.open(str(src), "wb") as stream:
            stream.setparams((1, 2, 8000, 0, "NONE", ""))
            stream.writeframes(self.serial.to_bytes(4, "little") + bytes(15996))
        context = dict(ale_offset_hz=0, overruns=[], live=[])
        job = dict(site="test", radio="r1", start_utc=UTC, format="wav", input_bytes=src.stat().st_size,
                   input_sha256=sha(src), profile="bigbrain-v3", profile_sha256=bq.digest(self.profile),
                   context_sha256=bq.digest(context))
        return self.add(src, job, context)

    def claim(self, worker):
        lease = self.q.claim(worker)
        self.case.assertIsNotNone(lease, "nothing to claim")
        return lease

    def give(self, lease):
        """Controller to worker: the export package only, in a new private directory."""
        self.serial += 1
        package = self.home / f"package{self.serial}"
        self.q.export(lease, package)
        row = self.row(lease.job_id)
        (package / "stub.json").write_bytes(bq.canonical(dict(job=json.loads(row["job"]),
                                                              context=json.loads(row["context"]),
                                                              profile=self.profile)))
        attempt = scratch(lease.worker) / f"{os.getpid()}-{self.home.name}-{self.serial}"
        sudo("cp", "-r", package, attempt)
        sudo("chown", "-R", f"{lease.worker}:{lease.worker}", attempt)
        sudo("install", "-d", "-m", "0700", "-o", lease.worker, "-g", lease.worker, attempt / "out")
        shutil.rmtree(package)
        return attempt

    def take(self, attempt, name="out/result"):
        """Worker to controller: copy the bundle into a private drop owned by the controller."""
        self.serial += 1
        drop = self.home / f"incoming{self.serial}"
        sudo("cp", "-rP", attempt / name, drop)
        sudo("chown", "-R", f"{os.getuid()}:{os.getgid()}", drop)
        drop.chmod(0o700)
        return drop

    def stub(self, lease, words=0, pause=0.):
        attempt = self.give(lease)
        proc = subprocess.Popen(as_user(lease.worker, "/usr/bin/python3", "-IB", OPT / "stub.py", attempt,
                                        words, pause))
        return attempt, proc

    def stub_result(self, lease, words=0):
        attempt, proc = self.stub(lease, words)
        self.case.assertEqual(proc.wait(30), 0)
        drop = self.take(attempt)
        sudo("rm", "-rf", attempt)
        return drop

    def invariants(self):
        """From the files and the ledger. Returns the number of unreferenced hidden stages."""
        rows = [dict(r) for r in self.q.db.execute("SELECT * FROM jobs")]
        self.case.assertEqual({r["id"] for r in rows}, set(self.originals))
        for r in rows:
            src, digest = self.originals[r["id"]]
            job = json.loads(r["job"])
            self.case.assertEqual(sha(src), digest, "source input changed")
            self.case.assertEqual(sha(self.ledger / "inputs" / job["input_sha256"]), digest, "committed input lost")
            self.case.assertLessEqual(r["attempts"], 3)
            final = self.archive / r["id"]
            if r["state"] == "done":
                self.case.assertEqual(sha(final / "result.json"), r["receipt"], "receipt without its publication")
            elif r["state"] != "publishing":
                self.case.assertFalse(final.exists(), "publication without ownership")
        names = {p.name for p in self.archive.iterdir()} - {".store-id"}
        stages = {n for n in names if n.startswith(".incoming-")}
        self.case.assertLessEqual(names - stages, set(self.originals), "unknown or duplicate publication")
        self.case.assertFalse(stages & {r["temp"] for r in rows if r["state"] == "done"})
        return len(stages)


def claimer(args, name, barrier, pipe):
    q = bq.Queue(*args, clock=lambda: 100)
    while pipe.recv():
        barrier.wait(timeout=30)
        pipe.send(q.claim(name))
    q.close()


def held_publish(args, now, lease, drop, point, pipe):
    """A controller process that stops at one step of publication until told to continue."""
    armed = [point]

    def hook(event, a):
        if not armed or event not in ("open", "os.rename") or isinstance(a[0], int):
            return
        path = os.fsdecode(a[0])
        if ((armed[0] == "copy" and event == "open" and "/.incoming-" in path
             and path.endswith("/audio.results.json") and "x" in (a[1] or ""))
                or (armed[0] == "intent" and event == "os.rename" and "/.incoming-" in path)
                or (armed[0] == "renamed" and event == "open" and path.endswith(f"/{lease.job_id}/result.json"))):
            armed.clear()
            pipe.send(("at", point))
            pipe.recv()

    q = bq.Queue(*args, clock=lambda: now)
    sys.addaudithook(hook)
    try:
        receipt = q.publish(lease, drop)
        if point == "committed":  # published, but the reply has not left the controller
            pipe.send(("at", point))
            pipe.recv()
        pipe.send(("ok", receipt))
    except BaseException as error:
        pipe.send(("error", f"{type(error).__name__}: {error}"))


class Case(unittest.TestCase):
    def hold(self, rig, lease, drop, point):
        parent, child = mp.get_context("spawn").Pipe()
        proc = mp.get_context("spawn").Process(target=held_publish,
                                               args=(rig.args, rig.now, lease, drop, point, child))
        proc.start()
        child.close()
        self.addCleanup(lambda: (proc.kill(), proc.join()))
        self.assertTrue(parent.poll(30))
        self.assertEqual(parent.recv(), ("at", point))
        return proc, parent


class Races(Case):
    def test_accounts_cannot_reach_controller_or_each_other(self):
        rig = Rig(self)
        rig.stub_job()
        for user, other in (WORKERS, WORKERS[::-1]):
            for target in (rig.ledger / "jobs.sqlite", rig.archive / ".store-id", scratch(other)):
                self.assertNotEqual(subprocess.run(as_user(user, "/usr/bin/ls", target),
                                                   capture_output=True).returncode, 0, f"{user} can read {target}")
                done("isolation: refused reads")

    def test_simultaneous_claim(self):
        rig = Rig(self)
        spawn = mp.get_context("spawn")
        barrier, claimers = spawn.Barrier(2), {}
        for name in WORKERS:
            parent, child = spawn.Pipe()
            proc = spawn.Process(target=claimer, args=(rig.args, name, barrier, child))
            proc.start()
            self.addCleanup(lambda p=proc: (p.kill(), p.join()))
            claimers[name] = parent
        for _ in range(ROUNDS):
            key = rig.stub_job()
            for pipe in claimers.values():
                pipe.send(True)
            leases = []
            for pipe in claimers.values():
                self.assertTrue(pipe.poll(30))
                leases.append(pipe.recv())
            self.assertEqual(leases.count(None), 1, "not exactly one owner")
            lease = next(x for x in leases if x)
            self.assertEqual((lease.job_id, rig.row(key)["attempts"]), (key, 1))
            forged = bq.Lease(key, next(w for w in WORKERS if w != lease.worker), lease.token, lease.expires)
            drop = rig.stub_result(lease)
            with self.assertRaises(bq.Stale):
                rig.q.publish(forged, drop)
            receipt = rig.q.publish(lease, drop)
            self.assertEqual(rig.q.publish(lease, drop), receipt)
            shutil.rmtree(drop)
            done("claim race: rounds with one owner")
            done(f"claim race: won by {lease.worker}")
        for pipe in claimers.values():
            pipe.send(False)
        self.assertEqual(rig.invariants(), 0)
        self.assertEqual(rig.q.metrics()["done"], ROUNDS)

    def test_worker_killed_or_frozen_mid_bundle(self):
        rig = Rig(self)
        for i in range(ROUNDS):
            frozen = i % 2
            key = rig.stub_job()
            first, second = WORKERS if i % 4 < 2 else WORKERS[::-1]
            old = rig.claim(first)
            attempt, proc = rig.stub(old, words=50, pause=.3)
            deadline = time.monotonic() + 30
            while sudo("cat", attempt / "out" / "mid", check=False).returncode:
                self.assertLess(time.monotonic(), deadline)
                time.sleep(.01)
            pid = sudo("cat", attempt / "out" / "mid").stdout
            sudo("kill", "-STOP" if frozen else "-KILL", pid)
            if not frozen:
                proc.wait(10)
                self.assertNotEqual(proc.returncode, 0)
                self.assertNotEqual(sudo("test", "-e", attempt / "out" / "result", check=False).returncode, 0)
                partial = rig.take(attempt, "out/.stage")
                with self.assertRaises((ValueError, OSError)):
                    rig.q.publish(old, partial)
                shutil.rmtree(partial)
            self.assertIsNone(rig.q.claim(second), "claimed a leased job")
            rig.now = old.expires
            self.assertEqual(rig.q.metrics()["expired"], 1)
            new = rig.claim(second)
            self.assertEqual(new.job_id, key)
            drop = rig.stub_result(new, words=50)
            receipt = rig.q.publish(new, drop)
            inode = (rig.archive / key / "result.json").stat().st_ino
            if frozen:  # the old worker wakes, finishes and hands in a complete late result
                deadline = time.monotonic() + 30
                while proc.poll() is None:  # sudo stops itself with its child, so wake both
                    self.assertLess(time.monotonic(), deadline)
                    sudo("kill", "-CONT", pid, proc.pid, check=False)
                    time.sleep(.05)
                self.assertEqual(proc.returncode, 0)
                late = rig.take(attempt)
                with self.assertRaises(bq.Stale):
                    rig.q.publish(old, late)
                shutil.rmtree(late)
                done("stale: late complete result refused")
            else:
                done("kill: partial bundle refused, job reassigned")
            self.assertEqual(rig.q.publish(new, drop), receipt)
            self.assertEqual((rig.archive / key / "result.json").stat().st_ino, inode)
            shutil.rmtree(drop)
            sudo("rm", "-rf", attempt)
            rig.now = 100
        self.assertEqual(rig.invariants(), 0)


class Controller(Case):
    def test_controller_killed_around_publication(self):
        for point in (*POINTS, "committed"):
            rig = Rig(self)
            for _ in range(CRASHES):
                key = rig.stub_job()
                lease = rig.claim("bbw1")
                drop = rig.stub_result(lease)
                expected = sha(drop / "result.json")
                proc, _pipe = self.hold(rig, lease, drop, point)
                proc.kill()
                proc.join(10)
                rig.restart()
                state = rig.row(key)["state"]
                self.assertEqual(state, {"copy": "leased", "committed": "done"}.get(point, "publishing"))
                rig.q.recover()
                self.assertEqual(rig.q.publish(lease, drop), expected)
                inode = (rig.archive / key / "result.json").stat().st_ino
                self.assertEqual(rig.q.publish(lease, drop), expected)
                self.assertEqual((rig.archive / key / "result.json").stat().st_ino, inode)
                self.assertIsNone(rig.q.claim("bbw2"))
                shutil.rmtree(drop)
                done(f"controller SIGKILL at {point}: recovered, same receipt")
            stages = rig.invariants()
            self.assertEqual(stages, CRASHES if point == "copy" else 0)
            done("unreferenced hidden stages left for quarantine", stages)


class Full(Case):
    def test_full_archive(self):
        rig = Rig(self, mib=8)
        for _ in range(8):
            key = rig.stub_job()
            lease = rig.claim("bbw1")
            drop = rig.stub_result(lease, words=300)
            expected = sha(drop / "result.json")
            filler = rig.archive / "filler"
            with filler.open("xb", buffering=0) as stream:
                try:
                    while stream.write(bytes(4096)):
                        pass
                except OSError as error:
                    self.assertEqual(error.errno, errno.ENOSPC)
                full = os.fstat(stream.fileno()).st_size
            for free in range(32):
                os.truncate(filler, full - free * 4096)
                os.sync()
                try:
                    receipt = rig.q.publish(lease, drop)
                    break
                except OSError as error:
                    self.assertEqual(error.errno, errno.ENOSPC)
                    self.assertEqual(rig.row(key)["state"], "leased")
                    self.assertFalse((rig.archive / key).exists())
                    self.assertFalse(list(rig.archive.glob(".incoming-*")), "stage left on a full disk")
                    done("full archive: ENOSPC, nothing published")
            else:
                self.fail("never fitted")
            filler.unlink()
            self.assertEqual((receipt, rig.q.publish(lease, drop)), (expected, expected))
            done("full archive: same receipt after space returned")
            shutil.rmtree(drop)
        self.assertEqual(rig.invariants(), 0)


class Mounts(Case):
    def fault(self, point, mode):
        rig = Rig(self)
        key = rig.stub_job()
        lease = rig.claim("bbw1")
        drop = rig.stub_result(lease, words=20)
        expected = sha(drop / "result.json")
        other = Store(rig.home / "replacement.img", 16)
        self.addCleanup(other.close)
        other.mount(rig.archive, fresh=True)  # prepare a same-identity replacement, then set it aside
        sudo("umount", rig.archive)
        proc, pipe = self.hold(rig, lease, drop, point)
        busy = sudo("umount", rig.archive, check=False)
        self.assertNotEqual(busy.returncode, 0, "a plain umount must be refused during publication")
        done("mount: plain umount refused while publishing")
        sudo("umount", "-l", rig.archive)
        if mode == "back":
            rig.store.mount(rig.archive)
        elif mode == "replaced":
            other.mount(rig.archive)
        pipe.send(True)
        self.assertTrue(pipe.poll(60))
        kind, value = pipe.recv()
        proc.join(10)
        if mode == "back":
            self.assertEqual((kind, value), ("ok", expected))
        else:
            self.assertEqual(kind, "error", f"receipt returned while the store was {mode}")
            self.assertEqual(rig.row(key)["state"], "publishing")
            if mode == "gone":
                self.assertEqual(list(rig.archive.iterdir()), [], "wrote into the bare mount point")
                with self.assertRaises((ValueError, OSError)):
                    rig.q.claim("bbw2")
                with self.assertRaises((ValueError, OSError)):
                    rig.q.recover()
            else:
                with self.assertRaises((ValueError, OSError)):
                    rig.q.recover()
                self.assertEqual({p.name for p in rig.archive.iterdir()}, {".store-id"})
                sudo("umount", rig.archive)
            rig.store.mount(rig.archive)
            rig.restart()
            rig.q.recover()
        self.assertEqual(rig.q.publish(lease, drop), expected)
        self.assertIsNone(rig.q.claim("bbw2"))
        self.assertEqual(rig.row(key)["state"], "done")
        self.assertEqual(rig.invariants(), 0)
        done(f"mount {mode} at {point}: passed")

    def test_mount_leaves_and_returns_during_publication(self):
        for point in POINTS:
            for mode in ("gone", "replaced", "back"):
                for i in range(int(os.environ.get("BBQ_MOUNTS", "5"))):
                    with self.subTest(point=point, mode=mode, i=i):
                        self.fault(point, mode)
                    self.doCleanups()


class Real(Case):
    """The #13 worker and the real decoders, one D3S scanner WAV and one 600S radio FLAC."""

    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, str(OPT / "tools"))
        import bigbrain
        cls.bb = bigbrain
        cls.spec = bigbrain.profile(OPT / "bin")

    def fixture(self, rig, form, seconds, noise=0):
        import numpy as np
        from scipy.io import wavfile
        from scipy.signal import resample_poly
        import gale_flac
        rig.serial += 1
        audio = rig.home / f"fixture{rig.serial}.wav"
        if form == "wav":
            text, assurance = b"LOCAL D3S FIXTURE", "UNVERIFIED"
            subprocess.run([OPT / "bin/m110d_tx", "--wid", "3", "--interleaver", "s", "--rate", "8000",
                            "--lead", ".4", "--tail", ".6", "--text", text.decode(), "-o", audio],
                           check=True, capture_output=True, timeout=30)
        else:
            text, assurance = b"MODEM REPLAY BENCH 123 ABCDEFGHIJKL 0123456789", "real"
            data = rig.home / "input.bin"
            data.write_bytes(text)
            subprocess.run([OPT / "bin/modem_tx_wav", "--mode", "600S", "--lead", ".4", "--tail", ".6", data,
                            audio], check=True, capture_output=True, timeout=30)
        rate, x = wavfile.read(audio)
        target = 8000 if form == "wav" else 48000
        if rate != target:
            x = np.clip(np.rint(resample_poly(x.astype(float), target // rate, 1)), -32768, 32767)
        pad = np.random.default_rng(rig.serial).normal(0, noise, max(0, seconds * target - len(x)))
        x = np.concatenate([x.astype(float), pad]).clip(-32768, 32767).astype("<i2")
        side = dict(closed=True, radio="r1", start_utc=UTC)
        if form == "wav":
            src = audio
            wavfile.write(src, 8000, x)
            side["seconds"] = len(x) / 8000
        else:
            src = rig.home / f"radio{rig.serial}.flac"
            writer = gale_flac.FlacWriter(src, 48000, 1)
            try:
                writer.write(x.tobytes())
            finally:
                writer.close()
            side["frames"] = len(x)
        side["decode_pending"] = sha(src)
        job, spec, context = self.bb.plan(src, side, "test", OPT / "bin")
        self.assertEqual(spec, self.spec)
        rig.add(src, job, context)
        return text, assurance

    def command(self, lease, attempt):
        return ["/usr/bin/python3", "-IB", OPT / "tools/bigbrain.py", attempt / ("audio." + self.form),
                "--site", "test", "--bin-dir", OPT / "bin", "--out", attempt / "out/result"]

    def work(self, lease, attempt, memory="1G", check=True):
        """One attempt in its own cgroup with the proposed limits. Records real peaks."""
        unit = f"bbq-{os.getpid()}-{time.monotonic_ns()}"
        script = ('"$@"; rc=$?; g=/sys/fs/cgroup$(cut -d: -f3 /proc/self/cgroup); '
                  'echo "$(cat $g/memory.peak) $(cat $g/pids.peak)" > ' + f"{attempt}/out/peaks; exit $rc")
        command = ["systemd-run", "--quiet", "--wait", "--pipe", "--collect", f"--unit={unit}",
                   f"--uid={lease.worker}", f"--gid={lease.worker}", "-p", "CPUQuota=200%",
                   "-p", f"MemoryMax={memory}", "-p", "MemorySwapMax=0", "-p", "TasksMax=64", "-p", "Nice=19",
                   "-p", "RuntimeMaxSec=3600", "-E", "OMP_NUM_THREADS=1", "-E", "OPENBLAS_NUM_THREADS=1",
                   "/bin/sh", "-c", script, "sh", *map(str, self.command(lease, attempt))]
        base = os.statvfs(scratch(lease.worker))
        high, started = 0, time.monotonic()
        proc = subprocess.Popen(["sudo", "-n", *command], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        while proc.poll() is None:
            now = os.statvfs(scratch(lease.worker))
            high = max(high, (base.f_bfree - now.f_bfree) * now.f_frsize)
            time.sleep(.02)
        output = proc.communicate()[0].decode(errors="replace")
        if proc.returncode:  # the reason systemd recorded, such as an OOM kill
            output += sudo("journalctl", "-u", unit, "--no-pager", "-o", "cat", check=False).stdout[-500:]
        if check:
            self.assertEqual(proc.returncode, 0, output)
        peaks = sudo("cat", attempt / "out/peaks", check=False).stdout.split()
        return proc.returncode, output, dict(wall_s=round(time.monotonic() - started, 1),
                                             scratch_high_bytes=high,
                                             memory_peak_bytes=int(peaks[0]) if peaks else None,
                                             tasks_peak=int(peaks[1]) if len(peaks) > 1 else None)

    def published(self, rig, lease, drop, text, assurance):
        receipt = rig.q.publish(lease, drop)
        self.assertEqual(rig.q.publish(lease, drop), receipt)
        result = json.loads((rig.archive / lease.job_id / "result.json").read_bytes())
        good, = [v for v in result["verdicts"] if v["success"]]
        self.assertEqual(good["result"], assurance)
        self.assertEqual((rig.archive / lease.job_id / good["payload_file"]).read_bytes(), text)
        return result

    def test_each_format_and_measure(self):
        for self.form in FORMATS:
            for seconds, noise in ((60, 0), (60, 100), (300, 100)):
                with self.subTest(form=self.form, seconds=seconds, noise=noise):
                    rig = Rig(self, self.spec)
                    text, assurance = self.fixture(rig, self.form, seconds, noise)
                    lease = rig.claim("bbw1")
                    attempt = rig.give(lease)
                    size = int(sudo("stat", "-c", "%s", attempt / ("audio." + self.form)).stdout)
                    if seconds > 60:  # does the first proposed cap hold?
                        trial = rig.give(lease)
                        rc, out, capped = self.work(lease, trial, check=False)
                        print(f"\nCAP {self.form} {seconds}s MemoryMax=1G rc={rc} {out.strip()[-600:]}", flush=True)
                        done(f"real {self.form}: {seconds} s under a 1 GiB cap " + ("failed" if rc else "fitted"))
                        self.assertEqual(rc != 0, sudo("test", "-e", trial / "out/result",
                                                       check=False).returncode != 0)
                        sudo("rm", "-rf", trial)
                    _rc, _out, numbers = self.work(lease, attempt, memory="8G")
                    drop = rig.take(attempt)
                    if noise:
                        rig.q.publish(lease, drop)
                    else:
                        self.published(rig, lease, drop, text, assurance)
                    bundle = sum(p.stat().st_size for p in drop.iterdir())
                    measured.append(dict(numbers, format=self.form, audio_s=seconds, noise_rms=noise,
                                         input_bytes=size, bundle_bytes=bundle))
                    print("\nMEASURE " + json.dumps(measured[-1], sort_keys=True), flush=True)
                    self.assertEqual(rig.invariants(), 0)
                    sudo("rm", "-rf", attempt)
                    done(f"real {self.form}: published, same receipt")
                self.doCleanups()

    def test_memory_limit_kills_without_a_bundle(self):
        for self.form in FORMATS:
            rig = Rig(self, self.spec)
            self.fixture(rig, self.form, 60)
            lease = rig.claim("bbw1")
            attempt = rig.give(lease)
            rc, _out, _numbers = self.work(lease, attempt, memory="24M", check=False)
            self.assertNotEqual(rc, 0)
            self.assertNotEqual(sudo("test", "-e", attempt / "out/result", check=False).returncode, 0)
            self.assertEqual(processes("bbw1"), [])
            rig.q.fail(lease)
            self.assertEqual(rig.invariants(), 0)
            sudo("rm", "-rf", attempt)
            done(f"real {self.form}: 24M memory cap left no bundle")

    def test_worker_killed_mid_decode(self):
        kills = int(os.environ.get("BBQ_REAL_KILLS", "10"))
        for self.form in FORMATS:
            landed = tries = 0
            while landed < kills:
                tries += 1
                self.assertLess(tries, 3 * kills, "the decode finishes before the kill lands")
                rig = Rig(self, self.spec)
                text, assurance = self.fixture(rig, self.form, 60, 100)
                old = rig.claim("bbw1")
                attempt = rig.give(old)
                proc = subprocess.Popen(as_user("bbw1", *self.command(old, attempt)),
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                pattern = f"{attempt}/out/.replay-*/decode.wav"
                deadline = time.monotonic() + 60
                while proc.poll() is None and sudo("sh", "-c", f"ls {pattern}", check=False).returncode:
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(.02)
                time.sleep(random.uniform(0, .5))
                main = subprocess.run(["pgrep", "-o", "-u", "bbw1", "-f", "bigbrain.py"],
                                      capture_output=True, text=True).stdout.strip()
                if not main or sudo("kill", "-KILL", main, check=False).returncode:
                    proc.wait(120)
                    reap("bbw1")
                    sudo("rm", "-rf", attempt)
                    self.doCleanups()
                    continue
                proc.wait(10)
                time.sleep(.1)
                # SIGKILL of the worker alone does not reach its decoder process group.
                done("real kill: decoder processes outliving the killed worker", len(processes("bbw1")))
                reap("bbw1")
                self.assertNotEqual(sudo("test", "-e", attempt / "out/result", check=False).returncode, 0)
                rig.now = old.expires
                new = rig.claim("bbw2")
                again = rig.give(new)
                self.work(new, again)
                drop = rig.take(again)
                with self.assertRaises(bq.Stale):
                    rig.q.publish(old, drop)
                self.published(rig, new, drop, text, assurance)
                self.assertEqual(rig.invariants(), 0)
                sudo("rm", "-rf", attempt, again)
                landed += 1
                done(f"real {self.form}: SIGKILL mid-decode, reassigned and published")
                self.doCleanups()

    def test_unit_stop_takes_the_decoders(self):
        for self.form in FORMATS:
            rig = Rig(self, self.spec)
            self.fixture(rig, self.form, 60, 100)
            lease = rig.claim("bbw1")
            attempt = rig.give(lease)
            unit = f"bbq-kill-{os.getpid()}-{self.form}"
            proc = subprocess.Popen(["sudo", "-n", "systemd-run", "--quiet", "--wait", "--collect",
                                     f"--unit={unit}", "--uid=bbw1", "--gid=bbw1",
                                     *map(str, self.command(lease, attempt))],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            deadline = time.monotonic() + 60
            while sudo("sh", "-c", f"ls {attempt}/out/.replay-*/decode.wav", check=False).returncode:
                self.assertIsNone(proc.poll())
                self.assertLess(time.monotonic(), deadline)
                time.sleep(.02)
            time.sleep(.5)
            self.assertGreater(len(processes("bbw1")), 1, "no decoder process was running")
            sudo("kill", "-KILL", sudo("systemctl", "show", "-p", "MainPID", "--value", unit).stdout.strip())
            self.assertNotEqual(proc.wait(30), 0)
            deadline = time.monotonic() + 10
            while processes("bbw1"):
                self.assertLess(time.monotonic(), deadline, "the unit left decoder processes")
                time.sleep(.05)
            self.assertNotEqual(sudo("test", "-e", attempt / "out/result", check=False).returncode, 0)
            rig.q.fail(lease)
            self.assertEqual(rig.invariants(), 0)
            sudo("rm", "-rf", attempt)
            done(f"real {self.form}: killed in its own unit, no decoder left")
            self.doCleanups()

    def test_full_worker_scratch(self):
        for self.form in FORMATS:
            rig = Rig(self, self.spec)
            text, assurance = self.fixture(rig, self.form, 60, 100)
            lease = rig.claim("bbw1")
            reference = None
            for free_kib in (8192, 0, 4, 64, 256, 512, 1024, 1536, 2048, 3072, 16384, 32768, 49152, 65536):
                attempt = rig.give(lease)
                if reference is None:  # an unconstrained run to compare against
                    self.work(lease, attempt)
                    drop = rig.take(attempt)
                    reference = json.loads((drop / "result.json").read_bytes())
                    sudo("rm", "-rf", attempt)
                    continue
                vfs = os.statvfs(scratch("bbw1"))
                fill = vfs.f_bavail * vfs.f_frsize - free_kib * 1024
                sudo("fallocate", "-l", fill, scratch("bbw1") / "filler")
                proc = subprocess.run(as_user("bbw1", *self.command(lease, attempt)), capture_output=True, text=True,
                                      timeout=600)
                sudo("rm", "-f", scratch("bbw1") / "filler")
                made = sudo("test", "-e", attempt / "out/result", check=False).returncode == 0
                if proc.returncode:
                    self.assertFalse(made, "a failed attempt left a bundle")
                    reason = ("ENOSPC reported" if "No space left" in proc.stderr else
                              "OSError in the decoder process" if "(OSError)" in proc.stderr else "other failure")
                    done(f"real {self.form}: full scratch, no bundle ({reason})")
                    print(f"\nFULL {self.form} free={free_kib}KiB: {proc.stderr.strip()[-300:]}", flush=True)
                else:  # it fitted: then it must be the complete result, never a truncated one
                    got = json.loads(sudo("cat", attempt / "out/result/result.json").stdout)
                    self.assertEqual((got["passes"], got["verdicts"], got["artifacts"]),
                                     (reference["passes"], reference["verdicts"], reference["artifacts"]),
                                     f"silently different result with {free_kib} KiB free")
                    done(f"real {self.form}: tight scratch, complete identical result")
                sudo("rm", "-rf", attempt)
            rig.q.fail(lease)
            new = rig.claim("bbw2")
            attempt = rig.give(new)
            self.work(new, attempt)
            self.published(rig, new, rig.take(attempt), text, assurance)
            self.assertEqual(rig.invariants(), 0)
            sudo("rm", "-rf", attempt)
            done(f"real {self.form}: other worker published after full scratch")
            self.doCleanups()


if __name__ == "__main__":
    unittest.main()
