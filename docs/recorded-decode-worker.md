# Recording decode worker

The live RTP receiver delivers bursts to the controller on the station. The recording worker
runs on the compute host and reads closed recordings on the data store. Its decoder reuses
the existing recording passes, with a wider, finer 110A offset search and a bounded sample-phase retry
for uncertain 110D WID 10 Short decodes. Complete WID 10 retry candidates are ranked by the fraction
of soft-bit confidence that supports their re-encoded path. The reported re-encode agreement still
counts decisions by sign. The recording result goes to the store's existing capture catalogue. Live SIS delivery, ARQ and ALE reply handling
continue through the station's live receiver.

## Enable and run

Gangleri runs it (issue #115). munin is Gangleri's big brain and decodes Gangleri's recordings only, so Har's map sets the
switch to `no` and Har decodes its own (Alex, 2026-12-11: "we can stop hars big brain system"; #225). Gangleri's map sets `recorded-decode-worker = yes` in the recorder's `gale-rx.conf`, with
`decode = yes` and `events = yes`, and name the services whose recordings go in `recorded-decode-services`.

**Which recordings go.** A closed recording goes when its service's table says `receive.overflow_engine: true`, or when
its service is named in `recorded-decode-services`. The amateur table says `false`, because its scan windows never go to
the overflow engine, so each station names the amateur service in its map. The overflow engine of the scanner is not
touched. Other recordings keep their local decode. The mover transfers the selected FLAC and sidecar after the
recording closes and settles. It stamps the sidecar with the source digest as `decode_pending`. While munin is
unavailable the recording waits on the store, and the live receive path on the station goes on.

**Munin.** `scripts/deploy_recorded_decode.sh`, run on saga, puts the worker on munin. It copies the worker's code, the
decoder's binaries from the station's own build, and the user unit templates
(`deploy/munin/gale-recorded-decode@.service` and `gale-recorded-decode@.timer`). Deployment disables the old shared
service and timer and enables one timer per store in `~/recorded-decode/stores.list`. Each timer starts its worker two
minutes after that store's pass ends. Each service runs at nice 19 with idle I/O, a CPU quota of 600% and a six-hour
timeout. `deploy/munin/run.sh` logs and skips an unmounted store. `--export STATION` makes a station share its store with munin alone, as `station-setup` stage 3 does.
`--mounts` installs the NFS client on munin and mounts each terminal's folder of its store at
`/mnt/greybeard-store/NAME` (NFSv4, soft with a timeout, mounted on first use). `--status` prints each store's timer, last run and mount, plus the scratch job count.

The compute account reads the recording tree and the RX event log, and writes only the radio's `captures`
folder. The store's export maps every client user to the station user. The worker uses a dedicated mode-0700 scratch
directory, `~/recorded-decode/scratch`, outside `/tmp`, `/var/tmp` and `/dev/shm`, and it stays between invocations.
On a host with a local `/scratch` disk (munin's NVMe) deployment makes it a link to `/scratch/recorded-decode`, so the
decoders' temporary files stay off the root disk. Its readers use `find -L`.
T2's `store` check reads Gangleri's side only. T2's `recorded` check reads each station's recordings against munin's
listings, and its `munin-decode` check reads munin's timers, caps, mounts and scratch folder (see "T2").

Run the worker by hand, on munin, with:

```sh
python3 -I tools/recorded_decode.py \
  --recordings "$RADIO_RECORDINGS_DIR" --scratch "$WORKER_SCRATCH" --bin-dir "$DECODER_BIN_DIR"
```

This command drains pending recordings in order. It runs at nice 19, pins the worker and
modem children to six allowed CPUs by default (`--cpus`), handles one recording at a time, and allows one hour per decode.
The worker runs up to one 110A offset attempt per pinned CPU in parallel.
A second invocation on the same radio folder exits while a worker is active there, even
when it names a different scratch directory. Workers on different radio folders run side by
side with separate scratch folders (`scratch/NAME`). The worker sorts the allowed CPUs and
assigns each store its CPU set starting at its zero-based index in `stores.list` times the CPU count,
wrapping through the allowed set. If you change the deployed CPU count, set the service's CPU quota to
100% times that count. The worker reads the
committed FLAC through the mount. Intermediate
WAVs and decoder files are private and cleaned up after each job. A new invocation clears
private job directories left by an abrupt stop before starting more work.

## Results and retry

The worker checks the recording digest before and after decoding. It verifies returned
payloads and decoder artifacts on the data store and publishes `CAPTURE.modems.json` last
using an atomic rename. The listing records the source SHA-256, decoder profile, modem digest,
and returned artifacts. Publication completes the pending job. A retry with the same source
reuses that listing. A source mismatch or a conflicting listing fails without replacing the
listing. The worker exits nonzero if a job could not be verified or finished.

A complete live decode contributes its sample timestamp and full payload SHA-256 through the
RX event writer. Within a recording's radio and sample-time interval, waveform, mode and full
payload SHA-256 pair one recording verdict with at most one live observation. The resulting
verdict has both entries in `sources`. Different payloads remain separate, and unmatched live
observations appear in `live_only`. Before the mover commits a recording, it snapshots matching
live observations from the recorder's private fallback log in the recording sidecar. The
worker joins that evidence with the store's event log and counts an observation present in
both only once. Completed listings remain immutable. Observations that arrive after their
source has been read are outside the snapshot.

## T1

Build the three real modem executables outside the checkout and use a private bench data
directory outside the system temporary directories.

```sh
cmake -S third_party/m110-modem -B "$BENCH_BUILD_DIR" -DCMAKE_BUILD_TYPE=Release
cmake --build "$BENCH_BUILD_DIR" --target m110a_rx modem_tx_wav m110_lan
cmake -E copy third_party/m110-modem/test/rx/reencode_check.py "$BENCH_BUILD_DIR/bin/"
RECORDED_DECODE_BIN="$BENCH_BUILD_DIR/bin" RECORDED_DECODE_WORK="$BENCH_DATA_DIR" \
  python3 -I tests/test_recorded_decode.py
```

The bench sends generated bursts over simulated RTP air and saves the same audio as FLAC.
It checks live recovery of the first burst, recording recovery of both bursts, full-digest
correlation using private fallback evidence, idempotent publication and rejection of a source
hash mismatch. It interrupts a real decode and checks scratch cleanup and the absence of
a published result before retry. It also checks cleanup after successful and failed decodes.

To include the WID 10 Short recovery case, add `m110d_rx` and `m110d_chan` to the build
targets and set `RECORDED_WID10_VECTORS` to the independent 110D vector directory containing
its README and the source WAV. The worker reads the impaired FLAC from the bench store and
publishes the recovered payload. The test checks the reference text after publication.

## T2

Choice 6 runs two read-only checks for the worker (`tools/agent_walk.py`, `recorded_verdict` and `munin_verdict`):

- `recorded`, on each station, as the user gale-rx runs as. Over the last two day folders of the radio's recordings, it
  counts the recordings stamped `decode_pending`, those with munin's listing for that exact digest and profile (and,
  for the first three, the FLAC's own digest), those that wait over 3 hours with no listing, listings or files that do
  not match, and recordings decoded on the station anyway. It fails on the switch not being `yes`, any mismatch and
  any local decode. Recordings waiting over 3 hours are munin's backlog: the check reports their count and passes
  (Alex, 2026-12-11: "do not wait on the recording drain we would never do that in real world").
- `munin-decode`, on munin, from saga. It checks each store's timer, nice 19, CPU quota, timeout, last run result
  and mount. A pass that ended `timeout` or `signal` is reported as backlog. The check also verifies that the scratch folder holds
  no job folder (`decode-*`) or a job is running. On the station itself, where the link to munin carries the engine's port only, it skips.
