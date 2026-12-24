#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Deterministic off-air comparisons. Requires real builds, see docs/receiver-replay.md."""
import argparse
from contextlib import chdir, closing, contextmanager
import hashlib
import json
from pathlib import Path
import platform
import re
import socket
import subprocess
import sys
import tempfile
import time

import numpy as np
import scipy
from scipy.io import wavfile
from scipy.signal import hilbert, resample_poly

T0 = 1700000000
DIAL = 5010000
CENTER = 5000000
RATE = 80000
GRID = "0,-125,125,-250,250,-375,375,-500,500"
CASES = ("clean", "weak", "offset", "adjacent", "gapped")


def check(ok, why):
    if not ok:
        raise RuntimeError(why)


def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def run(*cmd, **kw):
    p = subprocess.run(cmd, capture_output=True, timeout=90, **kw)
    check(p.returncode == 0, f"{Path(cmd[0]).name}: exit {p.returncode}: {p.stderr[-400:]!r}")
    return p


def objects(p):
    return [json.loads(line) for line in p.stdout.splitlines() if line.strip()]


def usb(pcm, dial, rate=RATE, scale=1.0):
    # Analytic upper sideband, positive frequency above the synthetic center.
    x = resample_poly(hilbert(pcm.astype(float)), rate // 8000, 1)
    return scale * x * np.exp(2j * np.pi * (dial - CENTER) * np.arange(len(x)) / rate)


def write_iq(path, iq):
    check(np.isfinite(iq).all() and np.max(np.abs(iq)) < 32767, "invalid or clipped CS16")
    np.rint(np.column_stack([iq.real, iq.imag])).astype("<i2").tofile(path)


def fixture(args, work, case):
    iq = np.zeros(5 * RATE, dtype=complex)
    truth = {}
    for i in range(2 if case == "adjacent" else 1):
        wav, txt = work / "words.wav", work / "truth.txt"
        dial = DIAL + i * 5000
        snr = "-3" if case == "weak" else "26"
        run(args.bin / "make_ale_wav", "--truth", txt, wav, snr, "1", str(16 + i))
        truth[dial] = [(int(t) / 8000, w) for t, w in (s.split() for s in txt.read_text().splitlines())]
        rate, pcm = wavfile.read(wav)
        check(rate == 8000 and len(truth[dial]) == 4, "ALE generator changed")
        signal = usb(pcm, dial + (125 if case == "offset" else 0), scale=.35 if i else .125)
        check(len(signal) <= len(iq), "fixture exceeds visit")
        iq[:len(signal)] += signal
    if case == "gapped":
        iq[148 * RATE // 100:166 * RATE // 100] = 0
    path = work / "visit.cs16"
    write_iq(path, iq)
    return path, truth


@contextmanager
def engine(args, role):
    """An isolated loopback engine. For overflow reserve an unlistened station port."""
    if role == "local":
        yield []
        return
    with socket.socket() as addr, socket.socket() as down:
        down.bind(("127.0.0.1", 0))
        addr.bind(("127.0.0.1", 0))
        endpoint = addr.getsockname()
        addr.close()
        here = "127.0.0.1:" + str(endpoint[1])
        route = ["--engine", here]
        if role == "remote":
            route = ["--engine", "127.0.0.1:" + str(down.getsockname()[1]), "--overflow-engine", here]
        with subprocess.Popen([args.bin / "ale-engine", "--listen", here, "--tag", role, "--threads", "2"],
                              stdout=subprocess.DEVNULL, stderr=subprocess.PIPE) as child:
            try:
                for _ in range(100):
                    if child.poll() is not None:
                        raise RuntimeError(child.stderr.read()[-400:])
                    try:
                        with socket.create_connection(endpoint, timeout=.25):
                            break
                    except ConnectionRefusedError:
                        time.sleep(.02)
                else:
                    raise TimeoutError("loopback engine did not start")
                yield route
            finally:
                child.terminate()
                try:
                    child.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    child.kill()
                    raise


def scan(args, work, iq, role, *options):
    plan = work / "visit.plan"
    plan.write_text(f"rate {RATE}\nbw_khz 60\ndwell 9\nwindow {CENTER} {DIAL} {DIAL + 5000}\n")
    own = work / "identity"
    own.write_text("IMT\n")
    # Even --replay --t0 reads local/wwv/clock.json on startup.
    with tempfile.TemporaryDirectory(dir=work) as private, engine(args, role) as route:
        result = run(args.bin / "ale-scan", "--plan", plan, "--default-service", "fixture",
                     "--own", own, "--replay", f"{CENTER}={iq}", "--t0", str(T0),
                     "--cycles", "1", "--threads", "2", "-v", *route, *options, cwd=private)
    if role != "local":
        check(b"engine finished visit 1: 40000 audio samples" in result.stderr, result.stderr[-500:])
    rows = objects(result)
    check(all(r["clock"] == "host" for r in rows), "ambient scanner clock correction")
    check(all(r["engine"] == role and r["service"] == "fixture" and r["window"] == 1
              for r in rows), "route fallback or wrong service/window")
    # Replay exactly the emitted lines through the scanner's own cue classifier and ring.
    seq, count, *channels = map(int, run(args.probe, "cues", "IMT", input=result.stdout).stdout.split())
    check(all(ch == DIAL // 1000 for ch in channels), "cue on wrong channel")
    check(count == int(seq > 0), "unmerged repeated TO")
    return rows, (seq, count)


def reference(args, iq, work, dial, offsets=None):
    pcm = work / "channel.raw"
    lines = run(args.probe, iq, pcm, str(dial), offsets or "0").stdout.decode().splitlines()
    delay = float(lines[0].split()[1])
    return pcm, delay, link_result(args, dial, pcm, 8000, offsets, delay, lines)


def link_result(args, dial, pcm, rate, offsets, delay, lines):
    probe = [(w, float(t) / 1000 - delay, int(off), int(fec)) for w, t, off, fec in
             (s.split() for s in lines[1:])]
    # A regular input file keeps all samples in one timebase. No control
    # client, station, playback or radio. Any reply bytes fail this run.
    # The controller omits --offsets. Compare that actual CLI default to
    # the explicit single-branch probe, so changing the default is visible.
    search = [] if offsets is None else ["--offsets", offsets]
    with pcm.open("rb") as audio:
        link = run(args.bin / "ale-link", "--self", "ZZZ", "--control", "127.0.0.1:0",
                   "--ignore-allcall", "--ignore-anycall", "--rate", str(rate), "--channel-hz", str(dial),
                   *search, "-v", stdin=audio)
    check(not link.stdout and b", 0 frames sent, 0 link(s) up" in link.stderr, "unexpected ALE response")
    heard = re.findall(r" word (\w+) (...) fec (\d+) votes \d+ sinad \S+ offset (-?\d+)", link.stderr.decode())
    # The seeded generator emits only TO and TIS words, each with three Basic-38 characters.
    def word(kind, chars):
        return "%06x" % ({"TO": 2, "TIS": 5}[kind] << 21 | ord(chars[0]) << 14 |
                         ord(chars[1]) << 7 | ord(chars[2]))
    check([(word(k, c), int(off), int(fec)) for k, c, fec, off in heard] ==
          [(w, off, fec) for w, _, off, fec in probe], "ale-link and Rx callback disagree")
    return probe


def link48(args, dial, pcm48, delay, offsets=None):
    rows = run(args.probe, "link48", pcm48, offsets or "0").stdout.decode().splitlines()
    lag = delay + float(rows[0].split()[1])
    return link_result(args, dial, pcm48, 48000, offsets, lag, rows)


def offline(args, pcm, delay, soft):
    options = ["--soft"] if soft else []
    rows = objects(run(args.bin / "ale-rx", "--raw", *options, pcm))
    return file_words(rows, delay)


def file_words(rows, delay):
    return [(r["word"], r["sample"] / 8000 - delay, r["offset_hz"], r["fec"]) for r in rows]


def measure(rows, sent):
    # Match by time before comparing bits, so repeated address words are not duplicates.
    slots, delta, offsets, fec = [], [], [], []
    for w, t, off, n in rows:
        slot = min(range(len(sent)), key=lambda i: abs(sent[i][0] - t))
        err = round((t - sent[slot][0]) * 1000, 3)
        check(abs(err) <= 35 and sent[slot][1] == w, f"false or late word {w} at {t}, expected {sent}")
        check(not slots or slot + 1 > slots[-1], f"duplicate or reversed word slot {slot + 1}")
        slots.append(slot + 1)
        delta.append(err)
        offsets.append(off)
        fec.append(n)
    return dict(slots=slots, end_error_ms=delta, offsets_hz=offsets, fec=fec)


def two_g(args, work, case, bb):
    iq, truth = fixture(args, work, case)
    result = dict(iq_sha256=sha(iq), truth={str(k): v for k, v in truth.items()}, channels={}, cues={})
    for dial, sent in truth.items():
        pcm, delay, link = reference(args, iq, work, dial)
        row = dict(pcm_sha256=sha(pcm), delay_ms=round(delay * 1000, 6), link=measure(link, sent))
        raw = work / "radio.raw"
        audio48(np.fromfile(pcm, "<i2")).tofile(raw)
        row["pcm48_sha256"] = sha(raw)
        row["link48"] = measure(link48(args, dial, raw, delay), sent)
        row["hard"] = measure(offline(args, pcm, delay, False), sent)
        row["soft"] = measure(offline(args, pcm, delay, True), sent)
        path = work / str(dial)
        path.mkdir()
        wavfile.write(path / "channel.wav", 8000, np.fromfile(pcm, "<i2"))
        lost = [[1.48 + delay, .18]] if case == "gapped" else []
        manifest, dest = archive(bb, args, path, path / "channel.wav", lost=lost)
        row["archive_counts"] = manifest["passes"]
        report = json.loads((dest / "audio.results.json").read_text())
        row["gap_words"] = [report["ale"][tag]["words_in_overrun"] for tag in ("hard", "soft")]
        check(row["gap_words"] == [0, int(case == "gapped")], "wrong ALE gap attribution")
        check(not any(manifest["passes"][k] for k in ("m110a", "m110d", "appc")), "false modem detection")
        for tag in ("hard", "soft"):
            saved = (dest / f"audio.ale-{tag}.jsonl").read_text().splitlines()
            actual = file_words([json.loads(line) for line in saved], delay)
            check(measure(actual, sent) == row[tag] and manifest["passes"][tag] == len(saved),
                  f"BIGBRAIN and ale-rx {tag} disagree")
        if case == "offset":
            result["cat_activity"] = cat_activity(args, raw)
            row["link48_grid"] = measure(link48(args, dial, raw, delay, GRID), sent)
            row["link_grid"] = measure(reference(args, iq, work, dial, GRID)[2], sent)
        if dial == DIAL:
            result["cat_words"] = {sq: cat_scan(args, work, raw, sq) for sq in ("off", "6")}
        result["channels"][str(dial)] = row
    routes = [("local", "local", []),
              ("station", "station", []), ("overflow", "remote", [])]
    if case == "offset":
        routes.append(("local_grid", "local", ["--offsets", GRID]))
    for name, role, opts in routes:
        words, cues = scan(args, work, iq, role, *opts)
        result["cues"][name] = cues
        check(all(r["khz"] * 1000 in truth for r in words), "unexpected channel")
        for dial, sent in truth.items():
            items = [(r["word"], r["unix"] - T0, r["offset_hz"], r["fec"]) for r in words
                     if r["khz"] * 1000 == dial]
            result["channels"][str(dial)][name] = measure(items, sent)
    validate(case, result)
    return result


def validate(case, result):
    for dial, metrics in result["channels"].items():
        for name, row in metrics.items():
            if not isinstance(row, dict) or name == "archive_counts":
                continue
            expected = [1, 2, 3, 4]
            if case == "offset" and name in ("link", "link48", "local"):
                expected = []
            if case == "gapped" and name != "soft":
                expected = [1, 3, 4]
            check(row["slots"] == expected, f"{case} {dial}/{name}: review changed coverage {row}")
            check(all(off == (125 if case == "offset" else 0) for off in row["offsets_hz"]),
                  f"{case} {name} selected a different offset")
        check(metrics["station"] == metrics["overflow"], "engine placement altered results")
    target = str(DIAL)
    for name, actual in result["cues"].items():
        n = sum(slot <= 2 for slot in result["channels"][target][name]["slots"])
        check(actual == (n, int(n > 0)), f"unexpected cue count for {name}")
    expected = [result["truth"][target][i - 1][1] for i in result["channels"][target]["local"]["slots"]]
    for margin, words in result["cat_words"].items():
        check(words == expected, f"{case} CAT squelch {margin}: review changed words")


def cat_activity(args, raw):
    lines = run(args.probe, "activity", raw).stdout.splitlines()
    rows = [tuple(map(int, line.split())) for line in lines]
    # margin, 8 kHz samples fed, last activity (0 for none), sync, words, hold
    check(rows == [(-1, 9200, 9200, 0, 0, 1), (6, 9200, 0, 0, 0, 0)],
          f"unexpected pre-word squelch activity {rows}")
    return {str(m) if m >= 0 else "off": dict(samples=n, last_activity=last or None,
                                               sync=bool(sync), words=words, held=bool(held))
            for m, n, last, sync, words, held in rows}


def cat_scan(args, work, raw, margin):
    # The scanner exposes scan squelch only for the CAT audio test path.
    # A file supplies all audio and this test stub accepts one fixture dial.
    plan = work / "cat.plan"
    plan.write_text(f"service fixture\nrate 48000\nbw_khz 3\ndwell 4\nreceiver audio\n"
                    f"window {DIAL} {DIAL}\nchan {DIAL} TEST fixture\n")
    helper = work / "fake_cat.py"
    helper.write_text("""#!/usr/bin/env python3
import sys
print("ready set-only cat_p95_ms=30 after_set_ms=50", flush=True)
for line in sys.stdin:
    if line.strip() == "quit":
        break
    if line.strip() != "set 5010000":
        sys.exit(2)
    print("ok set-only cat_ms=30", flush=True)
""")
    helper.chmod(0o700)
    p = run(args.bin / "ale-scan", "--plan", plan, "--source", "cat-audio",
            "--data-file", plan, "--cat-port", work / "inert", "--cat-helper", helper,
            "--audio-file", f"{DIAL}={raw}", "--scan-squelch", margin,
            "--cycles", "1", "--threads", "1", "-v", cwd=work)
    rows = objects(p)
    check(all(r["khz"] == DIAL / 1000 and r["engine"] == "local" and r["clock"] == "host"
              for r in rows), "CAT channel or clock")
    return [r["word"] for r in rows]


def audio48(pcm):
    y = resample_poly(pcm.astype(float), 6, 1)
    return np.clip(np.rint(y), -32768, 32767).astype("<i2")


def queued_replay(bb, args, work, source, side, dest):
    """Use a fresh local #47 ledger and store for this fixture. No external adapter."""
    import bigbrain_queue as bq
    root, store = work / "ledger", work / "store"
    root.mkdir(mode=0o700)
    store.mkdir(mode=0o700)
    identity = "8" * 64
    (store / ".store-id").write_text(identity + "\n")
    job, profile, context = bb.plan(source, side, "bench", args.bin)
    with closing(bq.Queue(root, store, identity, bb.digest(profile), create=True)) as queue:
        key = queue.submit(job, context, source, closed=side["closed"])
        lease = queue.claim("fixture")
        exported, audio = queue.export(lease, work / "package")
        check(exported == job and sha(audio) == job["input_sha256"], "wrong export")
        metadata = json.loads(audio.with_suffix(".json").read_text())
        result = bb.replay(audio, metadata, "bench", args.bin, dest)
        check(result["job_id"] == key, "job identity changed in transit")
        receipt = queue.publish(lease, dest)
        check(queue.publish(lease, dest) == receipt == sha(dest / "result.json"), "lost reply mismatch")
        check(queue.metrics()["done"] == 1 and {p.name for p in store.iterdir()} == {".store-id", key},
              "expected one publication")
        check({p.name: sha(p) for p in dest.iterdir()} == {p.name: sha(p) for p in (store / key).iterdir()},
              "published bytes differ")
        check(sha(root / "inputs" / job["input_sha256"]) == sha(source) == job["input_sha256"],
              "original or retained input changed")
    print("verified publication", key, file=sys.stderr, flush=True)
    return result


def archive(bb, args, work, source, *, lost=None):
    private = work / "private"
    private.mkdir(mode=0o700)
    side = dict(closed=True, radio="fixture", start_utc="2026-12-01T01:02:03Z",
                decode_pending=sha(source), lost=lost or [])
    dest = private / "results"
    if args.queue_dir:
        result = queued_replay(bb, args, work, source, side, dest)
    else:
        result = bb.replay(source, side, "bench", args.bin, dest)
    check(set(result["passes"]) == {"m110a", "appc", "m110d", "hard", "soft"}, "incomplete profile")
    return result, dest


def bw0(args, work, bb):
    source = work / "bw0.wav"
    gen = objects(run(args.bin / "ale3g-gen", "BW0", "pdu=handshake", "command=1", "--out", source))[0]
    rate, samples = wavfile.read(source)
    check(rate == 8000, "expected BW0 at 8 kHz")
    results = {}
    for mode, cmd, data in [
            ("file", [source], None),
            ("stream8", ["--bw0-stream", "8000"], samples.tobytes()),
            ("stream48", ["--bw0-stream", "48000", "--bw0-levels"], audio48(samples).tobytes())]:
        frames = [r for r in objects(run(args.bin / "ale3g-decode", *cmd, input=data)) if r.get("mode") == "BW0"]
        check(len(frames) == 1, f"BW0 count {mode}: {len(frames)}")
        hit = frames[0]
        check(hit["verdict"] == "pass" and hit["bits"] == gen["bits"] and hit["crc_pass"] == 1 and
              hit["pdu"]["command"] == 1 and hit["pdu"]["pdu"] == "RLSU_Handshake", "BW0 mismatch")
        check(abs(hit["start_s"] - .2) <= .01 and abs(hit["end_s"] - .81) <= .01, "BW0 time mismatch")
        results[mode] = {k: hit[k] for k in ("start_s", "end_s", "start_sample", "end_sample", "crc_pass")
                         if k in hit}
    silence = bytes(16000)
    decoder = [args.bin / "ale3g-decode", "--bw0-stream", "8000"]
    pair = objects(run(*decoder, input=samples.tobytes() + silence + samples.tobytes()))
    check(len(pair) == 2 and all(f["bits"] == gen["bits"] and f["verdict"] == "pass" for f in pair),
          "BW0 pair missing or invalid")
    check(abs(pair[1]["start_sample"] - pair[0]["start_sample"] - len(samples) - 8000) <= 8,
          "BW0 pair timing drift")
    check(not objects(run(*decoder, input=silence * 4)), "BW0 false positive on silence")
    results["pair_start_samples"] = [f["start_sample"] for f in pair]
    manifest, _ = archive(bb, args, work, source)
    check(manifest["outcome"] == "no-decodes" and not any(manifest["passes"].values()),
          "review archive BW0 coverage change or false positive")
    return dict(wav_sha256=sha(source), bits=gen["bits"], measured=results, archive=manifest["passes"])


def render(args, work, mode, payload):
    data, wav = work / "in.bin", work / "modulated.wav"
    data.write_bytes(payload)
    commands = {
        "600S": ["modem_tx_wav", "--mode", mode, "--lead", ".4", "--tail", ".6", data],
        "C3200S": ["appc_tx", "--mode", "3200S", "--out-rate", "8000", "--in", data, "--out"],
        "D3S": ["m110d_tx", "--wid", "3", "--interleaver", "s", "--rate", "8000", "--lead", ".4",
                "--tail", ".6", "--text", payload.decode(), "-o"],
    }
    exe, *options = commands[mode]
    run(args.bin / exe, *options, wav)
    rate, pcm = wavfile.read(wav)
    check(rate in (8000, 48000), f"unexpected rate {rate}")
    if rate == 48000:
        pcm = resample_poly(pcm.astype(float), 1, 6)
    return np.pad(pcm, 8000)


def engineering(args, work, mode, bb, modules):
    # Feed one known, complete I/Q recording to both versions of air_decode.
    # Only files and an inert heartbeat. No CLI, takeover, keying or device path.
    a = argparse.Namespace(payload=mode, token="FIXTURE16")
    payload = f"MODEM TEST {mode} FIXTURE16".encode()
    pcm = render(args, work, mode, payload)
    path = work / "fixture.cs16"
    # rsp2-record defaults (tuner is above the dial on this path).
    iq_rate, tuner_offset = 2000000, 10000
    iq = usb(pcm, CENTER - tuner_offset, rate=iq_rate, scale=.09)
    write_iq(path, iq)
    frames = len(iq)
    del iq
    side = dict(rate=iq_rate, samples=frames, start_unix=T0, centre_offset_hz=tuner_offset,
                complete=True, lost_samples=0, unsized_gaps=0, overloads=0)
    rec = argparse.Namespace(cs16=str(path), sidecar=lambda: side.copy())
    session = argparse.Namespace(beat=lambda: True)
    binary = args.bin / {"600S": "m110a_rx", "C3200S": "appc_rx", "D3S": "m110d_rx"}[mode]
    stats = {}
    for name, eng in modules.items():
        scratch = work / name
        scratch.mkdir()
        r = argparse.Namespace(scratch=str(scratch), rec={}, trash=[])
        check(eng.air_payload(a) == payload, "payload format changed")
        check(eng.air_decode(session, r, rec, a, str(binary)), f"engineering mismatch {name} {mode}: {r.rec}")
        check(r.rec["bit_errors"] == 0 and r.rec["received_bytes"] == len(payload), "bit error")
        audio = scratch / "air.wav"
        stats[name] = dict(audio_sha256=sha(audio), bit_errors=r.rec["bit_errors"],
                           bytes=r.rec["received_bytes"], synced=r.rec["sync"], eom=r.rec["terminated"])
        for fault in ("lost_samples", "unsized_gaps", "overloads"):
            broken = argparse.Namespace(cs16=str(path), sidecar=lambda: dict(side, **{fault: 1}))
            try:
                eng.capture_audio(broken, session)
            except eng.Failed:
                continue
            raise RuntimeError(f"{name} accepted {fault}")
    check(stats["pinned"] == stats["candidate"], "engineering audio or outcome drift")
    manifest, dest = archive(bb, args, work, work / "candidate/air.wav")
    good = [v for v in manifest["verdicts"] if v["success"]]
    check(len(good) == 1 and (dest / good[0]["payload_file"]).read_bytes() == payload,
          f"archive payload mismatch {mode}")
    check(good[0]["sources"] == ["archive"], "unexpected live observation")
    checked = "real" if "reencode_serial.py" in bb.PROGRAMS else "UNVERIFIED"  # runtimes without the D/C check
    expected = {"600S": ("110A", "600S", "real"), "C3200S": ("110B-AppC", "3200S", checked),
                "D3S": ("110D", "WID3 short", checked)}
    check(tuple(good[0][k] for k in ("waveform", "mode", "result")) == expected[mode],
          f"unexpected archive labels {mode}")
    check(sum(manifest["passes"].values()) == 1, "extra or missing archive detection")
    return dict(iq_sha256=sha(path), iq_frames=frames, iq_rate=iq_rate, centre_offset_hz=tuner_offset,
                payload_sha256=hashlib.sha256(payload).hexdigest(),
                engineering=stats, archive=manifest["passes"], verdict=good[0]["result"],
                mode=good[0]["mode"], waveform=good[0]["waveform"])


def load_engineering(path, bb_tools):
    import importlib.util
    check(sha(path) == "b6e63e82059b8694c8358005d9c823fa2d074889e3b9865448b51ddb28699327",
          "expected Station eba03e7 tools/eng_direct.py")
    spec = importlib.util.spec_from_file_location("eng_pinned", path)
    pinned = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(pinned)
    import eng_direct
    check(Path(eng_direct.__file__).parent == Path(bb_tools), "expected candidate from Station runtime")
    return dict(pinned=pinned, candidate=eng_direct)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--bin", type=Path, required=True, help="directory of fixture and receiver programs")
    p.add_argument("--runtime", type=Path, required=True, help="Station replay runtime with bigbrain.py")
    p.add_argument("--pinned-eng", type=Path, required=True, help="Station eba03e7 eng_direct.py")
    p.add_argument("--probe", type=Path, required=True, help="compiled receiver_probe.cpp")
    p.add_argument("--queue-dir", type=Path, help="optional Station #47 verification directory")
    args = p.parse_args()
    args.bin = args.bin.resolve()
    args.probe = args.probe.resolve()
    sys.path.insert(0, str(args.runtime.resolve() / "tools"))
    import bigbrain as bb
    modules = load_engineering(args.pinned_eng.resolve(), args.runtime.resolve() / "tools")
    check(bb.PROFILE == "bigbrain-v3" and bb.ALE_OFFSETS == GRID, "profile changed")
    extra = ("ale-scan", "ale-engine", "ale-link", "make_ale_wav", "ale3g-gen",
             "ale3g-decode", "appc_tx", "m110d_tx")
    programs = {n: sha(args.bin / n) for n in (*bb.PROGRAMS, *extra)}
    programs["receiver_probe"] = sha(args.probe)
    drivers = {k: sha(Path(m.__file__)) for k, m in modules.items()}
    results = dict(architecture=platform.machine(), python=platform.python_version(),
                   numpy=np.__version__, scipy=scipy.__version__, programs=programs,
                   eng_direct=drivers, profile_sha256=bb.digest(bb.profile(args.bin)), ale2g={}, iq={})
    if args.queue_dir:
        folder = args.queue_dir.resolve()
        sys.path.insert(0, str(folder))
        import bigbrain_queue
        check(Path(bigbrain_queue.__file__).resolve() == folder / "bigbrain_queue.py", "wrong queue module")
        print("local queue SHA-256", sha(folder / "bigbrain_queue.py"), file=sys.stderr)
    for case in CASES:
        print("2G", case, file=sys.stderr, flush=True)
        with tempfile.TemporaryDirectory() as tmp:
            # A real station directory may contain a persisted +100 ms fix.
            # Poison only the disposable caller directory and keep all actual
            # scanner runs isolated. Host time and the 35 ms guard must hold.
            parent = Path(tmp).resolve()
            clock = parent / "local/wwv/clock.json"
            clock.parent.mkdir(parents=True)
            clock.write_text(json.dumps(dict(confirmed=True, utc_minus_anchor_s=.1,
                                             sigma_ms=2, t_unix=T0, band_khz=5000)))
            work = parent / "visit"
            work.mkdir()
            with chdir(parent):
                results["ale2g"][case] = two_g(args, work, case, bb)
    with tempfile.TemporaryDirectory() as tmp:
        print("3G BW0", file=sys.stderr, flush=True)
        results["bw0"] = bw0(args, Path(tmp), bb)
    for mode in ("600S", "C3200S", "D3S"):
        print("I/Q", mode, file=sys.stderr, flush=True)
        with tempfile.TemporaryDirectory() as tmp:
            results["iq"][mode] = engineering(args, Path(tmp), mode, bb, modules)
    print(json.dumps(results, sort_keys=True, indent=2))


if __name__ == "__main__":
    main()
