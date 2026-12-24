# BIGBRAIN v3 closed-file replay

This is the decode profile of mARScom #13. A replay runs once on a
closed **copy** and writes one private archive bundle. It has no transport
to SIS, ARQ, CAT or PTT. Keep the ordinary scanner hook, station services
and recording timers in their current configuration during review.

## Run a qualification job

Use the [replay build](../README.md#replay-build) and a directory of reviewed
executables. The profile requires these programs, and `profile.programs` records the
SHA-256 of each:

- receivers: `m110a_rx`, `m110d_rx`, `appc_rx`, `ale-rx`;
- 110A content check: `reencode_check.py`, `modem_tx_wav`;
- Appendix D and C content check: `reencode_serial.py`, `m110d_tx`, `appc_tx`.

The checks compare decoded bytes with the input signal using files in private
scratch. Take `tools/content_check.py`, `reencode_check.py` and
`reencode_serial.py` (the last two from `third_party/m110-modem/test/rx/`)
from the modem revision the qualification pins. The strict caller passes
`--require-rx-success` to the checker and requires its matching digest
evidence. An older checker cannot qualify a successful 110A result.

## Qualify the profile

On each target architecture, with clean checkouts of the pinned modem and link
revisions (`MODEM_PIN` and `LINK_PIN` in the script), run one command:

```sh
python3 -IB verification/qualify_bigbrain.py --modem "$modem" --link "$link" \
  --work "$new_private_dir" --report report.json
```

It needs CMake, a C++17 compiler, libsndfile and Python with NumPy, SciPy
and pyserial. It builds every tool twice from clean trees and requires identical
binaries. It then makes synthetic FLAC/WAV pairs: 110A 600S, Appendix C C3200S,
Appendix D D3S, a WID0 long burst past 160 s followed by a WID7 burst, 2G ALE
words, silence, noise and empty audio. It replays each format twice. Two cases
alter a payload after a real decode (one D3S byte, every C3200S byte): the real
check must call each `content wrong` and the bundle must list no payload. A third
alters one C3200S byte and only requires that it is never `real`. Negative
controls (truncated recording, uncommitted bytes, missing executable, failed
110A check, missing and failed D/C check, and timeout) must each end in an
error and publish nothing. The report holds names, digests, versions, results
and wall times. It holds no path or host name.

`.github/workflows/bigbrain-profile.yml` runs this on x86-64 and ARM64 runners,
runs the real-receiver tests, and compares the two reports
(`qualify_bigbrain.py --compare X.json Y.json --report out.json`). The profile
digest covers the binaries, so **each architecture has its own digest**. Payload
bytes and ALE words must be equal on both: a difference fails the comparison.

The fixtures are clean generated signals. They qualify the pipeline, not decoder
sensitivity. Private recordings and the impaired WID10 vector set
(`RECORDED_WID10_VECTORS`) are not part of this qualification.

Use a **closed manifest from the source owner**. The recording sidecar already
uses `closed`, `decode_pending` (SHA-256 over the exact file), `radio` and
`start_utc`. For a scanner, after close and verified transfer, preserve the
`src/data_capture.h` sidecar in a separate manifest, add the first three
fields there and keep `utc_start_unix`. The adapter accepts either UTC form.
Never mark an open WAV ready. Use a separate 0700 parent on the worker, with
room for a source copy, normalized PCM, per-pass output and the result. Do
not point it into scanner folders or the recordings store.

```sh
python3 -IB build/runtime/tools/bigbrain.py "$source" --sidecar "$manifest" \
  --bin-dir "$bin" --site bench --plan
python3 -IB build/runtime/tools/bigbrain.py "$source" --sidecar "$manifest" \
  --bin-dir "$bin" --site bench --out "$private/attempt-1"
```

`--plan` reads inputs and prints the immutable job as canonical JSON. Its ID
is SHA-256 over UTF-8 JSON with sorted keys, ASCII escapes, no spaces or final
newline and no non-finite values. Use the same read-only inputs for replay.
Optional `--events DIR` reads a **snapshot** of matching live event files
between `start_utc` and `end_utc`, combined with embedded `fallback_live`.
No credentials, station configuration or event transport is needed. A changed
evidence set makes a new job. Pass the same snapshot to both commands.
Normalize both endpoints to UTC before choosing daily files. An explicit
end must be timezone-aware, at or after the start and within one day.

A matching file hash identifies the staged bytes. Independently check the
source frame count before decoding. Preserve radio `frames` when present.
For a scanner, convert the DataCapture `seconds` field to 8 kHz samples.
The optional `context.source_frames` binds this check to the job. A physical
zero-byte input or a valid empty PCM WAV may return `empty-audio` only
when there is no conflicting frame count.

## One sample stream, five passes

The passes read the MIL-STD-188-110 serial-tone (110A) modes the pinned
`m110a_rx` AUTO detects, the MIL-STD-188-110D Appendix D 3 kHz waveforms, the
MIL-STD-188-110B Appendix C (STANAG 4539) waveforms and MIL-STD-188-141 2G ALE
words. Those standards define the waveforms, not a content check: the verdict
rules are the project's. The 110A check skips 75 bit/s and Harris modes, so
those stay `UNVERIFIED`. No standard governs the replay
settings in this table (search offsets, piece and cut lengths, overlap, retry
order, quality limits): they are engineering choices.

| Stage | Decision |
| --- | --- |
| Radio | Require 48 kHz 16-bit FLAC. Check decoder errors, STREAMINFO count, optional PCM checksum and sidecar count. A stream with unknown length requires an independent positive frame count. Average channels in float, resample 1:6 with the station polyphase filter, round and saturate to signed 16-bit. |
| Scanner | Require complete 8 kHz mono signed 16-bit PCM WAV. Check RIFF size, PCM format, alignment and the full data chunk. Preserve the samples. Convert each `lost` start and duration separately to integer samples before adding. |
| Both | Correct the measured `ale_offset_hz` once by shifting by its negative, zero if absent. The WAV and array sent to all passes carry the same PCM. The bundle records its WAV digest and sample count. |
| 110A | Use the recording worker's preamble and energy searches, 300 s chunks with 20 s overlap, 300 s maximum cut, residual offsets 0 then ±25 through ±200 Hz, negative first. Recut as needed. Match the success count exactly. AUTO may count a final preamble without a 0.5 s decode window. Require a successful nested receiver and matching mode, position, byte count and 12-digit SHA-256 prefix for the bytes reported by the checker. |
| Appendix D | Use the #11 numbered `m110d_rx --stream` parser with `--phase-retry --max-message 610`. Require acquisition, decoded payload, valid WID, DCD, EOM and consistent byte count. A cut fails the job. Overlapping audio loss is flagged on the individual burst. Each decoded payload gets the content check below. |
| Appendix C | Use `appc_rx --out-dir`. Above 1800 s, use 600 s overlap, a 0.5 s edge and the existing 1 s inter-piece duplicate rule. Validate raw burst and clean counts and typed lengths before overlap filtering. Reject a cap or parse failure. Each clean burst requires EOM and a readable payload of the declared size, then the content check below. |
| 2G ALE | Run `ale-rx` hard and `--soft`, each searching 0, ±125, ±250, ±375 and ±500 Hz. Keep both word streams, at `ale-rx`'s default gate of 3 Golay corrections per word. Validate each 24-bit word and its timestamp. Count gaps against the 3,136 samples ending at the reported sample, excluding a gap that only touches an endpoint. No 3G or link controller is implied. |

Both formats call `gale_rx.decode_audio`, `_start_passes`, `_decode_all` and
`capture_listing`. A content check that verifies every byte marks a 110A, D or
C burst `real`. A partial or not verifiable check remains `UNVERIFIED`. Wrong
content is withheld. A D or C payload completes the job only when its check
exits zero, reports the payload's length and SHA-256 prefix and says `content
ok`, `content wrong` or `content not verifiable`. A missing record, `not
checked` or `check failed` fails the job. The check runs inside the job's
one-hour deadline. The archive contains evidence only.

Limit of the check, measured on clean synthetic audio: one altered bit or byte in a
short payload can read `content not verifiable` instead of `content wrong`, so it
stays listed as `UNVERIFIED`. With one bit altered at 10 positions of a 46-byte
payload, D WID3 short gave 6 `content wrong` and 4 `content not verifiable`, and
C3200S gave 8 and 2. The few alterations tried in longer payloads (200 bytes and
more) all read `content wrong`. None was ever `real`.
Never feed its payloads to the live message handler, even for D_PDUs.

## Bundle and failures

`result.json` has schema `bigbrain-result/1` and `archive_only: true`.

- `job` binds site, radio, UTC start, format, input SHA-256 and byte count,
  profile name and SHA-256, and context SHA-256. `job_id` is its digest.
- `profile` holds the options, pass names, program and driver SHA-256 values
  and Python, NumPy and SciPy versions. `context` preserves the effective
  measured offset, gap windows, optional source frame count and live observations.
- `passes` counts 110A decodes, D acquisitions, C clean receipts, hard words
  and soft words. `verdicts` carry the modes, timings, EOM, quality, payload
  references, evidence and withholding reasons. `live_only` preserves unmatched
  evidence. A byte digest and compatible waveform/mode use up at most one
  live observation per burst. Exclude fallback samples outside the available
  time bounds. A conflicting byte count stays unmatched. Equal repeated
  payloads pair in order. This
  is evidence correlation, never permission to respond.
- `artifacts` lists each regular file beside the manifest with basename,
  bytes and SHA-256. The detailed results and two ALE logs accompany any
  nonempty replay. Wall time and optional installation metadata are
  excluded from those results so repeats can be compared directly.

Exit zero with `empty-audio` means there was no audio and no pass counts.
`no-decodes` means all five passes ran with no listed payload or ALE word.
`decoded` means at least one listed payload or word. A missing dependency,
failed invocation or content-check process, malformed required report,
changed input or tool, or deadline expiry leaves **no bundle**. The worker
uses one process group and a one-hour deadline. An input shorter than one
second with nonzero frames cannot satisfy the 110A search and is deferred.
A zero-exit empty D stream or ALE word stream is legal silence. Qualify those
executables against positive fixtures before approval.

The CLI exits 1 for every incomplete job and names the error class on stderr:
`ValueError` for a missing tool, an uncommitted input or a failed check,
`TimeoutError` for the deadline, `DecoderFailed` when a receiver pass exits with
an error, and `RuntimeError` for a recording or report that fails inside the
decoder process.

## Upgrade, reprocessing and rollback

A recording is done under this profile only when a complete bundle names its
input digest, its context digest and a `profile_sha256` that a passing
qualification report lists for that architecture. The name `bigbrain-v3` alone
is not enough. A v1/v2 listing, a normal scanner listing, an incomplete pass and
a bundle with another profile digest do not satisfy it. The `recorded_decode.py`
queue keeps its own v1/v2 compatibility and single-store locks, and its listings
do not count here.

A changed binary, driver, flag, or Python, NumPy or SciPy version gives a new
profile digest: qualify it before use. The digest does **not** cover libsndfile
or the C and C++ runtime libraries. The report records them: qualify again after
changing one. To reprocess, replay the closed bytes into a new directory under a
new job ID. Keep the earlier listings and bundles, and compare only results of
like profiles. A changed source, time or observation set also gives a new ID.
Live observations that match no archived burst stay in `live_only`.

A retry of the same job must be fenced by the controller before any shared
publication. To roll back, stop qualifying new jobs and keep the bundles for
inspection. Do not remove source files or change old listings.

Run `BIGBRAIN_BIN=/path/to/bench/bin M110D_BIN=/path/to/bench/bin ctest --test-dir build -R 'bigbrain|m110d_stream' --output-on-failure`.
The directory holds every program the profile requires. Without those environment variables, only the isolated tests run.
A successful bench check does not authorize deployment.
