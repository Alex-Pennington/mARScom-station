# BIGBRAIN v3 closed-file replay

This is the qualification path for mARScom #13 and #14. It runs once on a
closed **copy** and writes one private archive bundle. It has no transport
to SIS, ARQ, CAT or PTT. Keep the ordinary scanner hook, station services
and recording timers in their current configuration during review.

## Run a qualification job

Use the [replay build](../README.md#replay-build) and a directory of reviewed
executables. The profile requires `m110a_rx`, `m110d_rx`, `appc_rx`, `ale-rx`,
`modem_tx_wav` and a readable `reencode_check.py`. The last two compare 110A
bytes with the input signal using a file in private scratch. Pair the revised
[Modem #52](https://github.com/Alex-Pennington/mARScom-modem/pull/52)
`tools/content_check.py` and `reencode_check.py`. The strict caller passes
`--require-rx-success` to the checker and requires its matching digest
evidence. An older checker cannot qualify a successful 110A result.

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

| Stage | Decision |
| --- | --- |
| Radio | Require 48 kHz 16-bit FLAC. Check decoder errors, STREAMINFO count, optional PCM checksum and sidecar count. A stream with unknown length requires an independent positive frame count. Average channels in float, resample 1:6 with the station polyphase filter, round and saturate to signed 16-bit. |
| Scanner | Require complete 8 kHz mono signed 16-bit PCM WAV. Check RIFF size, PCM format, alignment and the full data chunk. Preserve the samples. Convert each `lost` start and duration separately to integer samples before adding. |
| Both | Correct the measured `ale_offset_hz` once by shifting by its negative, zero if absent. The WAV and array sent to all passes carry the same PCM. The bundle records its WAV digest and sample count. |
| 110A | Use the recording worker's preamble and energy searches, 300 s chunks with 20 s overlap, 300 s maximum cut, residual offsets 0 then ±25 through ±200 Hz, negative first. Recut as needed. Match the success count exactly. AUTO may count a final preamble without a 0.5 s decode window. Require a successful nested receiver and matching mode, position, byte count and 12-digit SHA-256 prefix for the bytes reported by the checker. |
| Appendix D | Use the #11 numbered `m110d_rx --stream` parser with `--phase-retry --max-message 610`. Require acquisition, decoded payload, valid WID, DCD, EOM and consistent byte count. A cut fails the job. Overlapping audio loss is flagged on the individual burst. |
| Appendix C | Use `appc_rx --out-dir`. Above 1800 s, use 600 s overlap, a 0.5 s edge and the existing 1 s inter-piece duplicate rule. Validate raw burst and clean counts and typed lengths before overlap filtering. Reject a cap or parse failure. Each clean burst requires EOM and a readable payload of the declared size. |
| 2G ALE | Run `ale-rx` hard and `--soft`, each searching 0, ±125, ±250, ±375 and ±500 Hz. Keep both word streams. Validate each 24-bit word and its timestamp. Count gaps against the 3,136 samples ending at the reported sample, excluding a gap that only touches an endpoint. No 3G or link controller is implied. |

Both formats call `gale_rx.decode_audio`, `_start_passes`, `_decode_all` and
`capture_listing`. A 110A check that verifies every byte can mark it `real`.
A partial check remains `UNVERIFIED`. Wrong content is withheld. C and D
remain `UNVERIFIED` even for clean bytes. The archive contains evidence only.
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

## Upgrade and rollback

The existing `recorded_decode.py` queue keeps its v1/v2 compatibility and
single-store locks. A v1/v2 listing, a normal scanner listing and an incomplete
pass cannot satisfy v3. Reprocess from the closed bytes in a fresh directory,
retain the prior evidence, and compare only like profiles. A changed binary,
driver, flag, source, time or observation set produces a new ID. A retry of
the same job must be fenced by the controller before any shared publication.
To roll back, stop qualifying new jobs and keep the bundles for inspection.
Do not remove source files or change old listings.

Run `BIGBRAIN_BIN=/path/to/bench/bin M110D_BIN=/path/to/bench/bin ctest --test-dir build -R 'bigbrain|m110d_stream' --output-on-failure`.
The directory also needs `m110d_tx` and `appc_tx` for the real synthetic
fixtures. Without those environment variables, only the isolated tests run.
A successful bench check does not authorize deployment.
