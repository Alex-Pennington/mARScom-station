#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Build the pinned receivers, replay synthetic FLAC/WAV pairs and write a public-safe report.

  qualify_bigbrain.py --modem DIR --link DIR --work NEW_DIR --report FILE
  qualify_bigbrain.py --compare REPORT REPORT --report FILE

The first form qualifies this checkout on this architecture. The second lists what differs
between two architectures. Neither opens a radio, a store or a service (docs/bigbrain.md).
"""
import argparse
import ctypes
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import time
from unittest.mock import patch

STATION = Path(__file__).resolve().parents[1]
MODEM_PIN = "b2d70973e197953344196055c17b26021c7d690c"
LINK_PIN = "1d8ad137de130b47bdbf216404d180f5545ff232"
REPEATS = 2
# (checkout, source directory inside it, targets)
BUILDS = (("modem", "third_party/m110-modem", ("m110a_rx", "modem_tx_wav", "m110d_rx", "m110d_tx")),
          ("modem", ".", ("appc_rx", "appc_tx")),
          ("link", ".", ("ale-rx", "make_ale_wav")))
CHECKERS = ("third_party/m110-modem/test/rx/reencode_check.py",
            "third_party/m110-modem/test/rx/reencode_serial.py")
DECODED = ("outcome", "passes", "payloads", "ale_words", "results", "withheld", "payload_files", "error")


def sha(data):
    return hashlib.sha256(data).hexdigest()


def judge(want, runs):
    """Why a case fails: every format repeated and identical, the formats agreeing, the expected result."""
    fails = []
    if set(runs) != {"flac", "wav"}:
        fails.append("needs a FLAC and a WAV run")
    for tag, rows in runs.items():
        if len(rows) < REPEATS:
            fails.append(tag + " was not repeated")
        if any(row != rows[0] for row in rows):
            fails.append(tag + " repeats differ")
    # result.json names the input, so its digest differs between the two formats.
    first = [{k: v for k, v in rows[0].items() if k != "result_sha256"} for rows in runs.values() if rows]
    if any(row != first[0] for row in first):
        fails.append("the FLAC and WAV results differ")
    for row in first:
        for key, value in want.items():
            if key == "ale_words":
                got = row.get(key, {})
                if any(not set(value) <= set(got.get(tag, ())) for tag in ("hard", "soft")):
                    fails.append("an expected ALE word is missing")
            elif key == "never":
                if not row.get("results") or value in row["results"]:
                    fails.append("a verdict that must never be " + value)
            elif row.get(key) != value:
                fails.append("unexpected " + key)
    return sorted(set(fails))


def compare_reports(a, b):
    """Differences between two architectures' reports. Decoded results are listed apart from the rest."""
    decoded, other = [], []
    for key in ("station_commit", "modem_commit", "link_commit"):
        if a[key] != b[key]:
            decoded.append(key + " differs: the reports do not qualify the same sources")
    for name in sorted(set(a["cases"]) | set(b["cases"])):
        left, right = a["cases"].get(name), b["cases"].get(name)
        if left is None or right is None:
            decoded.append(name + ": in one report only")
            continue
        if left["inputs"] != right["inputs"]:
            other.append(name + ": generated input bytes differ")
        for tag in sorted(set(left["runs"]) | set(right["runs"])):
            x, y = (c["runs"].get(tag, [{}])[0] for c in (left, right))
            for key in sorted(set(x) | set(y)):
                # The bundle and its manifest name the architecture's own binaries.
                if key != "result_sha256" and x.get(key) != y.get(key):
                    (decoded if key in DECODED else other).append(f"{name} {tag}: {key} differs")
    return {"schema": "bigbrain-comparison/1", "decoded_differences": decoded, "other_differences": other,
            "profile_sha256": {r["architecture"]: r["profile"]["sha256"] for r in (a, b)}}


def command(*args):
    return subprocess.run([str(a) for a in args], check=True, capture_output=True, text=True).stdout.strip()


def commit_of(path, pin=None):
    head = command("git", "-C", path, "rev-parse", "HEAD")
    if pin and head != pin:
        raise SystemExit(f"checkout is at {head}, the profile pins {pin}")
    if command("git", "-C", path, "status", "--porcelain", "--untracked-files=no"):
        raise SystemExit(f"checkout at {head} has modified files")
    return head


def build(roots, tree, out):
    """Every tool from a clean build tree, copied to out. Returns {name: SHA-256}."""
    out.mkdir(parents=True)
    for index, (repo, sub, targets) in enumerate(BUILDS):
        directory = tree / str(index)
        subprocess.run(["cmake", "-S", roots[repo] / sub, "-B", directory, "-DCMAKE_BUILD_TYPE=Release",
                        f"-DMARSCOM_MODEM={roots['modem']}"], check=True)
        subprocess.run(["cmake", "--build", directory, "-j", str(os.cpu_count()), "--target", *targets], check=True)
        for name in targets:
            found = [p for p in (directory / "bin" / name, directory / name) if p.is_file()]
            shutil.copy2(found[0], out / name)
    for checker in CHECKERS:
        shutil.copy2(roots["modem"] / checker, out / Path(checker).name)
    return {p.name: sha(p.read_bytes()) for p in sorted(out.iterdir())}


def library_versions(bin_dir):
    import numpy
    import scipy
    import serial
    import gale_flac
    lib = gale_flac.lib()
    lib.sf_version_string.restype = ctypes.c_char_p
    linked = {Path(os.path.realpath(line.split()[2])).name
              for line in command("ldd", bin_dir / "m110a_rx").splitlines() if "=>" in line}
    return {"compiler": command("c++", "--version").splitlines()[0],
            "cmake": command("cmake", "--version").splitlines()[0],
            "libc": " ".join(platform.libc_ver()), "libraries": sorted(linked),
            "libsndfile": lib.sf_version_string().decode(), "python": platform.python_version(),
            "numpy": numpy.__version__, "scipy": scipy.__version__, "pyserial": serial.VERSION}


def fixtures(bb, bins, home):
    """{case: (FLAC path, WAV path, expected result, live observations)}, all synthetic."""
    import numpy as np
    from scipy.io import wavfile
    from scipy.signal import resample_poly
    import gale_flac

    def clip(x):
        return np.clip(np.round(x), -32768, 32767).astype("<i2")

    def render(tool, *args):
        out = home / "rendered.wav"
        out.unlink(missing_ok=True)
        text = command(bins / tool, *[out if a is None else a for a in args])
        rate, x = wavfile.read(out)
        return rate, x, text

    def pair(name, rate, x):
        """A 48 kHz FLAC recording and the 8 kHz scanner WAV holding the samples it replays to."""
        if rate == 8000:
            x = clip(resample_poly(x.astype(float), 6, 1))
        elif rate != 48000:
            raise ValueError("unexpected fixture rate")
        flac, wav = home / (name + ".flac"), home / (name + ".wav")
        writer = gale_flac.FlacWriter(flac, 48000, 1)
        try:
            writer.write(x.tobytes())
        finally:
            writer.close()
        bb.rx.to_8k_mono(str(flac), str(wav))
        return flac, wav

    def message(name, text):
        path = home / (name + ".bin")
        path.write_bytes(text)
        return path

    def heard(waveform, mode, data, **change):
        return dict(waveform=waveform, mode=mode, sha256=sha(data), bytes=len(data),
                    sample_utc="2026-12-01T01:02:03.300000Z", **change)

    def decoded(*payloads, live_only=(), **extra):
        return dict(outcome="decoded", payloads=sorted(map(sha, payloads)), live_only=list(live_only), **extra)

    cases = {}
    text = b"MODEM REPLAY BENCH 123 ABCDEFGHIJKL 0123456789"
    data = message("short", text)
    # One observation that matches the burst and one that matches nothing: both must survive.
    matched = heard("110A", "600S", text)
    unmatched = heard("110A", "600S", b"not in this recording")
    rate, x, _ = render("modem_tx_wav", "--mode", "600S", "--lead", ".4", "--tail", ".6", data, None)
    cases["110A-600S"] = (*pair("110A-600S", rate, x), decoded(text, live_only=[unmatched], results=["real"]),
                          [matched, unmatched])
    rate, x, _ = render("appc_tx", "--mode", "3200S", "--out-rate", "8000", "--in", data, "--out", None)
    cases["AppC-C3200S"] = (*pair("AppC-C3200S", rate, x), decoded(text, results=["real"]),
                            [heard("110B-AppC", "C3200S", text)])

    def appendix_d(wid, interleaver, path):
        return render("m110d_tx", "--wid", str(wid), "--interleaver", interleaver, "--rate", "8000",
                      "--lead", ".4", "--tail", ".6", "--in", path, "-o", None)[:2]

    rate, x = appendix_d(3, "s", data)
    cases["110D-D3S"] = (*pair("110D-D3S", rate, x), decoded(text, results=["real"]),
                         [heard("110D", "D3S", text)])
    # 1500 bytes at WID0 (75 bit/s) runs past 160 s, with a second burst after it (RX-01).
    long_text = (b"BIGBRAIN LONG BURST 0123456789 " * 49)[:1500]
    rate, first = appendix_d(0, "l", message("long", long_text))
    _, second = appendix_d(7, "s", data)
    cases["110D-D0L-then-D7S"] = (*pair("110D-long", rate, np.concatenate((first, second))),
                                  decoded(long_text, text), [])

    rate, x, sent = render("make_ale_wav", None, "20", "3", "1")
    words = sent.split()
    if len(words) != 12:
        raise ValueError("unexpected ALE fixture")
    cases["2G-ALE"] = (*pair("2G-ALE", rate, x), dict(outcome="decoded", payloads=[], ale_words=words), [])
    quiet = dict(outcome="no-decodes", payloads=[], ale_words=[],
                 passes=dict(m110a=0, m110d=0, appc=0, hard=0, soft=0))
    cases["silence"] = (*pair("silence", 8000, np.zeros(80000, dtype="<i2")), quiet, [])
    rate, x, _ = render("make_ale_wav", "--pad", "20", None, "10", "0", "1")
    cases["noise"] = (*pair("noise", rate, x), quiet, [])

    flac, wav = home / "empty.flac", home / "empty.wav"
    flac.write_bytes(b"")
    wavfile.write(wav, 8000, np.zeros(0, dtype="<i2"))
    cases["empty-audio"] = (flac, wav, dict(outcome="empty-audio", payloads=[], passes={}), [])
    return cases


def sidecar(bb, path, live, **change):
    side = dict(closed=True, radio="bench", start_utc="2026-12-01T01:02:03Z",
                decode_pending=bb.rx.sha256_file(path)[0], fallback_live=live)
    return dict(side, **change)


def replayed(bb, path, side, bins, dest):
    """One run as the report records it, after checking the identity the bundle carries."""
    manifest = bb.replay(path, side, "bench", bins, dest)
    raw = (dest / "result.json").read_bytes()
    job, spec = manifest["job"], manifest["profile"]
    recorded = (json.loads(raw) == manifest and manifest["job_id"] == bb.digest(job)
                and job["input_sha256"] == sha(path.read_bytes()) and job["input_bytes"] == path.stat().st_size
                and job["radio"] == side["radio"] and job["start_utc"] == side["start_utc"]
                and job["format"] == path.suffix[1:] and job["profile_sha256"] == bb.digest(spec)
                and spec["flags"] == bb.FLAGS
                and spec["programs"] == {n: sha((bins / n).read_bytes()) for n in bb.PROGRAMS})
    if not recorded:
        raise SystemExit("a bundle does not record its job and tools: " + dest.name)
    for item in manifest["artifacts"]:
        if bb.rx.sha256_file(dest / item["file"]) != (item["sha256"], item["bytes"]):
            raise SystemExit("a bundle artifact does not match its digest: " + dest.name)
    words = {tag: [] for tag in ("hard", "soft")}
    for tag in words:
        log = dest / f"audio.ale-{tag}.jsonl"
        if log.is_file():
            words[tag] = [json.loads(line)["word"].lower() for line in log.read_text().splitlines()]
    artifacts = {a["file"]: a["sha256"] for a in manifest["artifacts"]}
    # The detailed report names its input (audio.flac or audio.wav): compare it without the name.
    report = None
    if artifacts.pop("audio.results.json", None):
        results = json.loads((dest / "audio.results.json").read_text())
        results.pop("file")
        report = sha(bb.canonical(results))
    return {"outcome": manifest["outcome"], "passes": manifest["passes"], "samples_8k": manifest["samples_8k"],
            "pcm_wav_sha256": manifest.get("pcm_wav_sha256"), "verdicts": manifest["verdicts"],
            "live_only": manifest["live_only"], "ale_words": words,
            "results": [v["result"] for v in manifest["verdicts"]],
            "withheld": sum("withheld" in v for v in manifest["verdicts"]),
            "payload_files": sorted(name for name in artifacts if name.endswith(".bin")),
            "payloads": sorted(sha((dest / v["payload_file"]).read_bytes())
                               for v in manifest["verdicts"] if "payload_file" in v),
            "artifacts": artifacts, "report_sha256": report,
            "result_sha256": sha(raw)}


def refusals(bb, bins, cases, home):
    """Negative controls: each must end in its own error and publish nothing."""
    flac, wav, _, live = cases["110A-600S"]
    d, c = (cases[name][:2] for name in ("110D-D3S", "AppC-C3200S"))
    failing = "raise SystemExit(2)\n"

    def variant(name, program=None, script=None):
        directory = home / name
        shutil.copytree(bins, directory)
        if program:
            (directory / program).unlink()
        if script:
            (directory / program).write_text(script)
        return directory

    truncated = []
    for path in (flac, wav):
        cut = home / ("truncated" + path.suffix)
        cut.write_bytes(path.read_bytes()[:path.stat().st_size // 2])
        truncated.append(cut)
    both = (flac, wav)
    return (("truncated-recording", truncated, bins, {}, None, "RuntimeError"),
            ("uncommitted-bytes", both, bins, dict(decode_pending="0" * 64), None, "ValueError"),
            ("missing-executable", both, variant("no-m110d", "m110d_rx"), {}, None, "ValueError"),
            ("failed-check", both, variant("bad-check", "reencode_check.py", failing), {}, None, "ValueError"),
            ("missing-serial-check", d, variant("no-serial", "reencode_serial.py"), {}, None, "ValueError"),
            ("failed-serial-check-D", d, variant("bad-serial", "reencode_serial.py", failing), {}, None,
             "ValueError"),
            ("failed-serial-check-C", c, home / "bad-serial", {}, None, "ValueError"),
            ("timeout", both, bins, {}, 0.05, "TimeoutError")), live


def altered_receiver(bins, directory, program, change):
    """The same tools with a receiver that decodes for real, then changes the payload it delivers.

    change is the body of alter(data) -> data. appc_rx delivers payload files, m110d_rx a text= line."""
    shutil.copytree(bins, directory)
    wrapper = directory / program
    wrapper.unlink()
    wrapper.write_text(f"""#!{sys.executable} -I
import pathlib, re, subprocess, sys

def alter(data):
    {change}

done = subprocess.run([{str(bins / program)!r}, *sys.argv[1:]], stdout=subprocess.PIPE)
out = done.stdout
if "--out-dir" in sys.argv:
    for path in pathlib.Path(sys.argv[sys.argv.index("--out-dir") + 1]).iterdir():
        path.write_bytes(alter(path.read_bytes()))
else:  # the fixtures' text is plain ASCII: one character is one byte
    def line(found):
        return b"text=" + b"".join(bytes([c]) if 32 <= c < 127 and c != 92 else b"\\\\x%02x" % c
                                   for c in alter(found[1]))
    out = re.sub(rb"(?m)^text=(.*)$", line, out)
sys.stdout.buffer.write(out)
sys.exit(done.returncode)
""")
    wrapper.chmod(0o700)
    return directory


MIDDLE_BYTE = "i = len(data) // 2; return data[:i] + bytes([data[i] ^ 0xFF]) + data[i + 1:]"
EVERY_BYTE = "return bytes(b ^ 0xFF for b in data)"


def qualify(modem, link, work, report_path):
    if work.exists():
        raise SystemExit("choose a new work directory")
    roots = {"modem": modem.resolve(), "link": link.resolve()}
    report = {"schema": "bigbrain-qualification/1", "architecture": platform.machine(),
              "station_commit": commit_of(STATION), "modem_commit": commit_of(roots["modem"], MODEM_PIN),
              "link_commit": commit_of(roots["link"], LINK_PIN)}
    os.umask(0o077)
    work.mkdir(mode=0o700, parents=True)
    work = work.resolve()
    # Configuring the station assembles the three projects' Python tools under runtime/tools.
    subprocess.run(["cmake", "-S", STATION, "-B", work / "station", f"-DMARSCOM_MODEM={roots['modem']}",
                    f"-DMARSCOM_LINK={roots['link']}", f"-DPython3_EXECUTABLE={sys.executable}"], check=True)
    bins = work / "bin"
    report["tools_sha256"] = build(roots, work / "build", bins)
    rebuilt = build(roots, work / "rebuild", work / "rebuilt")
    report["rebuild_identical"] = rebuilt == report["tools_sha256"]
    sys.path.insert(0, str(work / "station" / "runtime" / "tools"))
    import bigbrain as bb

    spec = bb.profile(bins)
    report["profile"] = {"sha256": bb.digest(spec), **spec}
    report["versions"] = library_versions(bins)
    home, out = work / "fixtures", work / "out"
    home.mkdir(mode=0o700)
    out.mkdir(mode=0o700)
    made = fixtures(bb, bins, home)
    report["cases"], report["seconds"] = {}, {}
    # Wall times stay out of the compared results. The check runs in the replay's forked child: it
    # inherits this wrapper and appends one line per check.
    checked, serial_check = work / "check-times.jsonl", bb.rx.serial_check

    def timed_check(conf, x, waveform, rec, data, sr=8000):
        began = time.monotonic()
        content = serial_check(conf, x, waveform, rec, data, sr)
        with checked.open("a") as log:
            log.write(json.dumps(dict(waveform=waveform, mode=rec.get("mode"), bytes=len(data),
                                      seconds=round(time.monotonic() - began, 2))) + "\n")
        return content

    def record(name, inputs, want, runs):
        fails = judge(want, runs)
        report["cases"][name] = {"result": "fail" if fails else "pass", "why": fails, "expected": want,
                                 "inputs": inputs, "runs": runs}
        print(f"{name}: {'FAIL ' + '; '.join(fails) if fails else 'pass'}", flush=True)

    for name, (flac, wav, want, live) in made.items():
        runs = {}
        times = report["seconds"][name] = {"replay": {}, "content_checks": []}
        for path in (flac, wav):
            tag = path.suffix[1:]
            rows = runs[tag] = []
            for n in range(REPEATS):
                checked.unlink(missing_ok=True)
                began = time.monotonic()
                with patch.object(bb.rx, "serial_check", timed_check):
                    rows.append(replayed(bb, path, sidecar(bb, path, live), bins, out / f"{name}-{tag}-{n}"))
                times["replay"].setdefault(tag, []).append(round(time.monotonic() - began, 1))
                if checked.exists():
                    times["content_checks"] += [json.loads(line) for line in checked.read_text().splitlines()]
        print(f"{name} seconds: {json.dumps(times)}", flush=True)
        record(name, {p.suffix[1:]: sha(p.read_bytes()) for p in (flac, wav)}, want, runs)

    # The real checker on bytes the signal does not carry. Each altered receiver has its own tool
    # directory, so it is no part of the profile digest above.
    for name, source_case, program, change, want in (
            ("content-wrong-D", "110D-D3S", "m110d_rx", MIDDLE_BYTE, None),
            ("content-wrong-C", "AppC-C3200S", "appc_rx", EVERY_BYTE, None),
            # A recorded limit (docs/bigbrain.md): one altered byte in a short Appendix C burst
            # may not be provably wrong. It must never be real.
            ("limit-C-one-byte", "AppC-C3200S", "appc_rx", MIDDLE_BYTE, dict(never="real"))):
        flac, wav, _, live = made[source_case]
        altered = altered_receiver(bins, home / name, program, change)
        runs = {}
        for path in (flac, wav):
            tag = path.suffix[1:]
            runs[tag] = [replayed(bb, path, sidecar(bb, path, live), altered, out / f"{name}-{tag}-{n}")
                         for n in range(REPEATS)]
        want = want or dict(outcome="no-decodes", results=["content wrong"], withheld=1, payloads=[],
                            payload_files=[], live_only=live)
        record(name, {p.suffix[1:]: sha(p.read_bytes()) for p in (flac, wav)}, want, runs)
        print(f"{name} verdicts: {runs['wav'][0]['results']}", flush=True)

    negative, live = refusals(bb, bins, made, home)
    for name, paths, directory, change, limit, error in negative:
        runs = {}
        for path in paths:
            tag = path.suffix[1:]
            rows = runs[tag] = []
            for n in range(REPEATS):
                before = sorted(out.iterdir())
                try:
                    with patch.object(bb.worker, "JOB_SECONDS", limit or bb.worker.JOB_SECONDS):
                        bb.replay(path, sidecar(bb, path, live, **change), "bench", directory,
                                  out / f"{name}-{tag}-{n}")
                    row = {"error": None}
                except Exception as exc:  # the class is the result; messages may hold local paths
                    row = {"error": type(exc).__name__}
                row["published_nothing"] = sorted(out.iterdir()) == before
                rows.append(row)
        record(name, {p.suffix[1:]: sha(p.read_bytes()) for p in paths},
               {"error": error, "published_nothing": True}, runs)

    report["qualified"] = report["rebuild_identical"] and all(
        c["result"] == "pass" for c in report["cases"].values())
    report_path.write_text(json.dumps(report, indent=1, sort_keys=True) + "\n")
    print(f"architecture {report['architecture']}, profile {bb.PROFILE} {report['profile']['sha256']}, "
          f"rebuild identical {report['rebuild_identical']}, qualified {report['qualified']}")
    return 0 if report["qualified"] else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--modem", type=Path)
    parser.add_argument("--link", type=Path)
    parser.add_argument("--work", type=Path, help="new directory for builds, fixtures and private bundles")
    parser.add_argument("--compare", type=Path, nargs=2, metavar="REPORT")
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    if args.compare:
        result = compare_reports(*(json.loads(p.read_text()) for p in args.compare))
        args.report.write_text(json.dumps(result, indent=1) + "\n")
        print(json.dumps(result, indent=1))
        return 1 if result["decoded_differences"] else 0
    if not (args.modem and args.link and args.work):
        parser.error("--modem, --link and --work are required")
    return qualify(args.modem, args.link, args.work, args.report.resolve())


if __name__ == "__main__":
    sys.exit(main())
