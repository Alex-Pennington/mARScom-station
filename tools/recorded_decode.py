#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Drain committed recording work from a mounted data store."""
import argparse
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
from rx_events import live_recording_observations
import gale_rx as rx  # noqa: E402

# Recording recovery can afford finer offset searches than the live feed.
PROFILE = "wide-110a-wid10-v2"
PREVIOUS_PROFILE = "wide-110a-v1"
OFFSETS = [0] + [sign * hz for hz in range(25, 201, 25) for sign in (-1, 1)]
JOB_SECONDS = 3600
FORBIDDEN_SCRATCH = (Path("/tmp"), Path("/var/tmp"), Path("/dev/shm"))


class DecoderFailed(Exception):
    """The child has reported a decoder failure. Stop the queue."""


def stop(_signum, _frame):
    raise InterruptedError("worker stopped")


def decode(base, conf, directory):
    """Run the decoder and its subprocesses on the worker's CPU set with one deadline."""
    run_bounded(directory, rx._decode, str(base) + ".flac", str(directory / "decode.wav"), conf)


def run_bounded(directory, worker, *args):
    """One deadline and process group for all children of a replay."""
    pid = os.fork()
    if pid == 0:
        try:
            os.setpgid(0, 0)
            os.environ["TMPDIR"] = str(directory)
            tempfile.tempdir = str(directory)
            worker(*args)
        except subprocess.CalledProcessError as exc:
            path = exc.cmd[0]
            error = exc.stderr or b""
            if isinstance(error, bytes):
                error = error.decode(errors="replace")
            reason = error.splitlines()[0] if error else "no stderr"
            print(f"ERROR {Path(path).name} ({path}) exit {exc.returncode}: {reason}. "
                  f"Redeploy {Path(path).name} with scripts/deploy_recorded_decode.sh", file=sys.stderr, flush=True)
            os._exit(2)
        except Exception as exc:
            print(f"Recording decoder failed ({type(exc).__name__})", file=sys.stderr, flush=True)
            os._exit(1)
        os._exit(0)
    try:
        try:
            os.setpgid(pid, pid)
        except ProcessLookupError:
            pass
        deadline = time.monotonic() + JOB_SECONDS
        while time.monotonic() < deadline:
            done, status = os.waitpid(pid, os.WNOHANG)
            if done:
                if os.waitstatus_to_exitcode(status) == 2:
                    raise DecoderFailed
                if status:
                    raise RuntimeError("recording decoder exited unsuccessfully")
                return
            time.sleep(0.1)
        raise TimeoutError("recording decode exceeded its wall-clock limit")
    finally:
        try:
            os.killpg(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        try:
            os.waitpid(pid, 0)
        except ChildProcessError:
            pass


def check_decoders(conf, scratch):
    """Exercise the actual decoder options on one second of silence before opening the queue."""
    import gale_flac

    with tempfile.TemporaryDirectory(prefix="decode-", dir=scratch) as work:
        base = Path(work) / "probe"
        writer = gale_flac.FlacWriter(base.with_suffix(".flac"), rx.RATE, 1)
        try:
            writer.write(bytes(rx.RATE * 2))
        finally:
            writer.close()
        decode(base, conf, Path(work))


def merge_evidence(result, live):
    """Pair each archived verdict with at most one byte-identical live observation."""
    unmatched = list(live)
    for verdict in result["verdicts"]:
        verdict["sources"] = ["recording"]
        for index, event in enumerate(unmatched):
            if (verdict["waveform"], verdict.get("mode"), verdict.get("sha256")) == (
                    event["waveform"], event["mode"], event["sha256"]):
                verdict["sources"].append("live")
                verdict["live_sample_utc"] = event["sample_utc"]
                unmatched.pop(index)
                break
    result["live_only"] = unmatched


def process(recording, captures, scratch, conf, dev, events):
    side_path = recording.with_suffix(".json")
    if side_path.is_symlink() or recording.is_symlink():
        return
    side = rx.read_side(str(recording.with_suffix("")))
    if side.get("closed") is not True or "decode_pending" not in side:
        return
    pending = side["decode_pending"]
    if not isinstance(pending, str) or not re.fullmatch(r"[a-f0-9]{64}", pending):
        raise ValueError("invalid recording digest")
    listing = captures / (recording.stem + ".modems.json")
    if listing.is_symlink():
        raise ValueError("the capture listing is a symlink")
    if listing.exists():
        with listing.open(encoding="utf-8") as stream:
            existing = json.load(stream)
        if existing.get("recording_sha256") != pending or existing.get("profile") not in (PREVIOUS_PROFILE, PROFILE):
            raise ValueError("a different capture listing already exists")
        return
    if recording.stat().st_dev != dev or rx.sha256_file(recording)[0] != pending:
        raise ValueError("the recording does not match its committed digest")
    if recording.stat().st_size == 0:
        # The recorder closed the file before it wrote a frame (a service restart). There is no audio to decode and
        # none will come, so this is not a deferral. Publish the normal listing with no decodes, so the recording
        # counts as handled and is not found again, and the run stays green.
        source = side.get("radio") or rx.LEGACY_STREAM_HEAD
        result = rx.capture_listing(str(recording.with_suffix("")), {}, side, conf, str(captures), recording.stem,
                                    source, recording.parent.name, dev, stream_radio=source)
        result.update(recording_sha256=pending, profile=PROFILE, artifacts=[], live_only=[],
                      modem_binary_sha256=conf["modem-binary-sha256"], note="no audio was written")
        rx.write_verified(str(listing), (json.dumps(result, indent=1) + "\n").encode(), dev)
        print("Recording listed without decodes (empty: no audio was written)", file=sys.stderr)
        return
    with tempfile.TemporaryDirectory(prefix="decode-", dir=scratch) as work:
        directory = Path(work)
        base = directory / recording.stem
        base.with_suffix(".flac").symlink_to(recording)
        rx.write_json(str(base) + ".json", side)
        decode(base, conf, directory)
        if recording.stat().st_dev != dev or rx.sha256_file(recording)[0] != pending:
            raise ValueError("the recording changed during decode")
        res, _ = rx.read_results(str(base))
        if res is None or (res.get("m110a") or {}).get("missing"):
            raise RuntimeError("the recording decoder produced no results")
        source = side.get("radio") or rx.LEGACY_STREAM_HEAD
        result = rx.capture_listing(str(base), res, side, conf, str(captures), recording.stem,
                                    source, recording.parent.name, dev, stream_radio=source)
        live = {}
        for observation in side.get("fallback_live", []) + live_recording_observations(events, side):
            key = tuple(observation[field] for field in ("sample_utc", "waveform", "mode", "sha256"))
            live[key] = observation
        merge_evidence(result, sorted(live.values(), key=lambda observation: observation["sample_utc"]))
        artifacts = []
        for suffix in (".results.json", ".ale-hard.jsonl", ".ale-soft.jsonl"):
            decoded = directory / (recording.stem + suffix)
            if decoded.is_file():
                name = recording.stem + ".recorded" + suffix
                digest, size = rx.copy_verified(str(decoded), str(captures / name), dev)
                artifacts.append({"file": name, "sha256": digest, "bytes": size})
        result.update(recording_sha256=pending, profile=PROFILE, artifacts=artifacts,
                      modem_binary_sha256=conf["modem-binary-sha256"])
        rx.write_verified(str(listing), (json.dumps(result, indent=1) + "\n").encode(), dev)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--recordings", required=True, type=Path, help="radio's recordings directory on the mounted store")
    parser.add_argument("--scratch", required=True, type=Path, help="dedicated private worker directory")
    parser.add_argument("--bin-dir", required=True, type=Path)
    parser.add_argument("--modem-commit")
    parser.add_argument("--cpus", type=int, default=6, help="number of allowed CPUs to pin the worker and its decoders to")
    parser.add_argument("--store-index", type=int, default=0, help="zero-based store index for CPU assignment")
    args = parser.parse_args()
    if args.cpus < 1:
        parser.error("--cpus must be positive")
    if args.store_index < 0:
        parser.error("--store-index must be nonnegative")
    try:
        recordings = args.recordings.resolve(strict=True)
        scratch = args.scratch.resolve(strict=True)
        st = scratch.stat()
        if any(root == scratch or root in scratch.parents for root in FORBIDDEN_SCRATCH):
            raise ValueError("worker scratch must be outside system temporary directories")
        if recordings == scratch or recordings in scratch.parents or scratch in recordings.parents:
            raise ValueError("worker scratch and the store must be separate")
        if st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != 0o700:
            raise ValueError("worker scratch must be private")
        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        os.nice(19)
        allowed = sorted(os.sched_getaffinity(0))
        start = args.store_index * args.cpus
        os.sched_setaffinity(0, {allowed[(start + i) % len(allowed)] for i in range(min(args.cpus, len(allowed)))})
        serial = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        fd = store_fd = lock_fd = None
        try:
            # A Linux abstract address holds one worker per store, whatever scratch path it names; workers on
            # different stores run side by side (Alex, 2026-12-11: "Parallel, more cores").
            # It disappears when the process and any forked decoder close it.
            try:
                serial.bind("\0gale-recorded-decode:" + hashlib.sha256(str(recordings).encode()).hexdigest()[:32])
            except OSError as exc:
                if exc.errno == errno.EADDRINUSE:
                    print("Worker stopped: another recorded-decode worker is running", file=sys.stderr)
                    return 1
                raise
            fd = os.open(scratch, os.O_RDONLY | os.O_DIRECTORY)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            for stale in scratch.glob("decode-*"):
                if stale.is_dir() and not stale.is_symlink():
                    shutil.rmtree(stale)
            conf = dict(rx.DEFAULTS, **{"bin-dir": str(args.bin_dir.resolve(strict=True)),
                                        "m110a-offsets": ",".join(map(str, OFFSETS)),
                                        "m110a-offset-jobs": len(os.sched_getaffinity(0)),
                                        "m110d-phase-retry": True,
                                        "strict-decoders": True,
                                        "modem-commit": args.modem_commit})
            try:
                check_decoders(conf, scratch)
            except RuntimeError:
                return 1
            events = recordings.parent / "modem-rx"
            store_fd = os.open(recordings, os.O_RDONLY | os.O_DIRECTORY)
            dev = os.fstat(store_fd).st_dev
            conf["modem-binary-sha256"] = rx.sha256_file(Path(conf["bin-dir"]) / "m110a_rx")[0]
            recordings = Path(f"/proc/{os.getpid()}/fd/{store_fd}")
            failed = False
            rec = recordings / "rec"
            if not rec.exists():
                return 0
            if rec.is_symlink() or rec.stat().st_dev != dev:
                raise rx.StoreGone("recording directory is outside the committed store")
            captures = recordings / "captures"
            captures.mkdir(mode=0o700, exist_ok=True)
            if not stat.S_ISDIR(captures.lstat().st_mode) or captures.stat().st_dev != dev:
                raise rx.StoreGone("capture directory is outside the committed store")
            lock_fd = os.open(captures / ".recorded-decode.lock",
                              os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            for day in sorted(rec.iterdir()):
                if not rx.DAY_RE.fullmatch(day.name) or day.is_symlink() or not day.is_dir():
                    continue
                if day.stat().st_dev != dev:
                    continue
                for recording in sorted(day.glob("*.flac")):
                    if not rx.STORE_NAME_RE.fullmatch(recording.name) or not recording.is_file():
                        continue
                    try:
                        process(recording, captures, scratch, conf, dev, events)
                    except InterruptedError:
                        raise
                    except (OSError, ValueError, RuntimeError) as exc:
                        print(f"Recording deferred ({type(exc).__name__})", file=sys.stderr)
                        failed = True
        finally:
            if lock_fd is not None:
                os.close(lock_fd)
            if store_fd is not None:
                os.close(store_fd)
            if fd is not None:
                os.close(fd)
            serial.close()
        return int(failed)
    except DecoderFailed:
        return 1
    except (OSError, ValueError) as exc:
        print(f"Worker stopped ({type(exc).__name__})", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
