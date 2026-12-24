# SPDX-License-Identifier: GPL-3.0-or-later
"""Stand-in worker for the ownership races. Writes a valid v3 bundle with synthetic ALE words.

It runs as a worker account inside its private attempt directory. It decodes nothing.
"""
import hashlib
import json
import os
from pathlib import Path
import sys
import time


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def main(attempt, words, pause):
    given = json.loads((attempt / "stub.json").read_bytes())
    job, context, profile = given["job"], given["context"], given["profile"]
    out = attempt / "out"
    stage = out / ".stage"
    stage.mkdir(mode=0o700)
    word = canonical(dict(type="TO", word="5266d4", t=.75, sample=6000)) + b"\n"
    ale = {tag: dict(exit=0, words=0, types={}, words_in_overrun=0) for tag in ("hard", "soft")}
    ale["hard"].update(words=words, types={"TO": words} if words else {})
    details = dict(m110a=dict(decoded=0, checks_failed=0, messages=[]), appc=dict(received=0, ok=True, bursts=[]),
                   m110d=dict(acquired=0, exit=0, cuts=0, max_message_s=610, messages=[]), ale=ale)
    files = {"audio.ale-hard.jsonl": word * words, "audio.ale-soft.jsonl": b"", "audio.results.json": canonical(details)}
    artifacts = []
    for name, data in sorted(files.items()):
        half = len(data) // 2
        with (stage / name).open("xb") as stream:
            stream.write(data[:half])
            stream.flush()
            if name == "audio.results.json":
                # The bundle is now incomplete. Tell the harness, then give it time to act.
                (out / "mid.tmp").write_text(str(os.getpid()))
                os.rename(out / "mid.tmp", out / "mid")
                time.sleep(pause)
            stream.write(data[half:])
        artifacts.append(dict(file=name, bytes=len(data), sha256=hashlib.sha256(data).hexdigest()))
    manifest = dict(schema="bigbrain-result/1", job=job, job_id=hashlib.sha256(canonical(job)).hexdigest(),
                    context=context, profile=profile, archive_only=True, outcome="decoded" if words else "no-decodes",
                    verdicts=[], live_only=[], pcm_wav_sha256=job["input_sha256"], samples_8k=8000,
                    artifacts=artifacts, passes=dict(m110a=0, appc=0, m110d=0, hard=words, soft=0))
    (stage / "result.json").write_bytes(canonical(manifest) + b"\n")
    os.rename(stage, out / "result")


if __name__ == "__main__":
    os.umask(0o077)
    main(Path(sys.argv[1]), int(sys.argv[2]), float(sys.argv[3]))
