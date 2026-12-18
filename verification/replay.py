"""Compare synthetic ALE words from reference and extracted replay-only scanners."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def run(*args):
    return subprocess.run(args, capture_output=True, check=True, text=True, timeout=90).stdout


def replay(reference, candidate, generator, iq_script):
    builds = {"reference": reference, "station": candidate}
    hashes = {key: {name: digest(root / name) for name in ("ale-scan", "ale-engine")}
              for key, root in builds.items()}
    results = []
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        plan, iq, truth, wave = (root / name for name in ("plan", "iq", "truth", "signal.wav"))
        plan.write_text("service synthetic\nrate 80000\nbw_khz 60\ndwell 18\n"
                        "window 5000000 4990000 5000000 5010000\n")
        for i, seed in enumerate((13, 21, 34)):
            run(generator, "--truth", truth, wave, "20", "2", str(seed))
            words = [line.split()[1] for line in truth.read_text().splitlines()]
            if not words:
                raise ValueError("empty signal")
            run(sys.executable, "-IB", iq_script, iq, "--rate", "80000", "--center-khz", "5000",
                "--secs", "20", "--seed", str(seed), f"{wave}:5010:-30:1")
            sample = {"seed": seed, "iq_sha256": digest(iq), "words": words}
            outputs = []
            for key in (list(builds) if i % 2 == 0 else list(reversed(builds))):
                start = time.perf_counter()
                lines = run(builds[key] / "ale-scan", "--plan", plan, "--replay", f"5000000={iq}",
                            "--t0", "1700000000", "--cycles", "1", "--offsets", "0", "--threads", "2")
                sample[key + "_ms"] = round(1000 * (time.perf_counter() - start), 3)
                rows = [json.loads(line) for line in lines.splitlines() if line.startswith("{")]
                if [row["word"] for row in rows] != words or any(
                        row["service"] != "synthetic" or row["khz"] != 5010 for row in rows):
                    raise ValueError(f"{key}: missing, wrong or misrouted words at seed {seed}")
                outputs.append(rows)
            if outputs[0] != outputs[1]:
                raise ValueError(f"decoder metadata drift at seed {seed}")
            results.append(sample)
    return {"sha256": hashes, "samples": results}


if __name__ == "__main__":
    if len(sys.argv) != 5:
        sys.exit("replay.py REFERENCE_BUILD STATION_BUILD MAKE_ALE_WAV MAKE_IQ_PY")
    print(json.dumps(replay(*(Path(v).resolve() for v in sys.argv[1:])), indent=2))
