# Closed BIGBRAIN jobs on the Ansible cluster

**Review prototype for mARScom #14.** This code runs only in an isolated
controller fixture. There is no installed service, network listener, inventory
change, playbook execution or job submission. It does not alter scanner
`decode_route.h` spooling or acknowledgments, the recording worker's directory
lock, capture watchers, or live, CAT, PTT, SIS and timed ARQ handling.

## Ownership

Use the existing [controller FIFO and private Ansible inventory](https://github.com/Alex-Pennington/greybeard-pi-cluster/blob/main/MANAGEMENT.md).
A future **reviewed named adapter** on that controller may own this ledger.
Never dispatch from issue text, open PRs or a station. Do not reuse another
workload's issue adapter or run a second fleet manager. Workers do not open
the database or the publication tree.

1. A station-side owner closes and hashes the file before ordinary transfer.
   Retain the station copy under its existing retention policy. A trusted
   controller validates the closed manifest using
   [Station #46](https://github.com/Alex-Pennington/mARScom-station/pull/46)
   `bigbrain.plan` and a separately approved profile digest for the target
   worker architecture. Planning on a host with different binaries produces
   a different digest. Qualify the target bundle and use its immutable spec.
2. `Queue.submit` accepts only the closed, approved v3 description and its
   observation context. ID = SHA-256 of canonical job JSON. It binds site,
   radio, UTC, input format, bytes and SHA-256, profile and context digests.
   If the owner supplies a source frame count or a scanner duration,
   preserve the normalized `source_frames` field in the context. The
   profile covers the complete set of passes. Preserve each independent
   reception and each changed profile. Resubmitting an existing ID cannot
   reset its state. The controller fsyncs the private input copy, links it
   without clobbering a prior copy, checks it back and commits the ledger.
   No input deletion or retirement is implemented.
3. `claim` uses SQLite `BEGIN IMMEDIATE`, one local database and the
   controller clock. A lease contains the ID, worker alias, a random token
   and a 75-minute expiry. Three attempts maximum, including explicit
   failures and expiries. FIFO within ready jobs, oldest first. A late result
   is fenced even if nobody reclaimed the work. Inspect failed rows manually.
   Keep the clock synchronized and pause on a clock step. The token stays
   with the controller's attempt record.
4. `export` rechecks the bytes and creates a new private package containing
   only `audio.wav` or `audio.flac` and `audio.json`. The sidecar carries
   `source_frames` as `frames` so the worker recomputes the original
   context digest. Ansible can stage a
   single attempt to a unique private directory. Use a fixed, reviewed
   worker command with a local copy of the qualified profile. The worker
   returns the result bundle to a private controller drop. It has no archive
   credentials. Do not ship the ledger, keys or station configuration.
5. The controller pins an already provisioned archive directory with an
   open descriptor, checks its independent 64-hex `.store-id` and creates a
   hidden staging directory there. It checks ownership, archive-only schema,
   job identity, profile, context, pass counts, file allowlist, lengths and
   digests. It checks each ALE word, its end sample and time, and the line
   count (maximum 4 KiB per word). Recount word types and loss against
   each 3,136-sample window ending at the reported sample. Reconstruct the
   first matching live observation for each archived payload from the
   approved context. Preserve every remaining observation in order.
   Successful verdicts must fit the
   corresponding receiver count and supply a payload from that receiver
   or the 110A content check's withholding record. A failed content check
   cannot publish a payload. Check the receiver rows against the payloads,
   including checker lengths and digest prefixes. Require all block verdicts
   for a verified 110A claim. Derive the whole block count from the mode
   and byte count. For a checked tail, include the EOM and 144-bit flush
   when counting interleaver blocks. Reject a missing 110A receiver, a
   D cut, a changed maximum message duration or a successful D payload
   without matching carrier, WID, interleaver, end marker and interval.
   Check the retained WAV chunk boundaries or the FLAC STREAMINFO,
   recording format and first frame sync. Compare normalized sample counts
   with the result and any supplied source frame count. The worker performs
   full FLAC decoding and checksum verification. The controller rejects
   symlinks, extra files, malformed results and false empty claims. It
   copies, fsyncs and reads back the files, then checks the token **again**
   while holding the writer lock.
6. A durable `publishing` intent records the staging name and result
   manifest SHA-256. Only the controller can rename that directory to the
   job ID. It verifies the final bytes and syncs the directory before
   committing `done`. Return that hash as the receipt only after commit.
   Replaying the same acknowledgment returns the same hash. A conflicting
   result never replaces an existing directory.

The ledger and input spool require a private local Linux filesystem, SQLite
with full sync, and one trusted controller. Use separate owner-only (0700)
roots for the ledger and pre-provisioned archive, 0600 for files, umask 077.
Require directory fsync, stable mount identity and same-filesystem atomic
rename on the archive. Validate these on the intended store before approval.
The test uses a local path and a simulated missing mount. A store marker verifies identity only. Transport trust and a reviewed worker
image are still required. A manifest cannot prove that a decoder actually ran.

## Limits and operations

Proposed pilot limits for review include one attempt per eligible worker,
one 110A offset job, a two-core CPU quota, single-threaded BLAS and OpenMP,
and nice 19. Apply the existing fleet health, memory, cooling and power gates.
Use a cgroup memory cap at most 60% of measured available RAM, zero swap,
a one-hour decoder deadline and a hard wrapper deadline below lease expiry.
The harness limits a manifest or detailed report to 16 MiB and a returned
bundle to 1 GiB. Preflight input duration and scratch headroom for source,
48 kHz unpacking, resampling, multiple passes and output. Defer oversize
inputs for separate qualification. Measure peak RSS and throughput on the
approved pilot before scaling. No worker writes to the live network.

- On startup check ledger identity, mount, health and capacity. Run
  `recover()` before issuing leases. A crash before the intent leaves an
  unreferenced hidden stage. Quarantine after reconciliation. A crash after
  the intent is recoverable before or after rename. A conflicting or missing
  committed result is a stop for investigation, never a blind overwrite.
- Sample `metrics()` for queue depth, leased and expired counts, pending
  publications, completed and failed totals, attempts, oldest outstanding
  seconds and pause state. Alert on expired leases, failed jobs, slow growth
  of completions, old intents, bad checksums, missing mounts, repeated low
  space or a change in profile coverage. Count delivery from committed IDs.
- Stop new submissions and call `pause()` to drain, or `pause(fence=True)`
  to revoke active leases. Preserve publish intents, input copies, prior
  listings, receipts and worker diagnostics. Recover durable intents when
  the correct store is available. A retry after storage failure may reuse a
  valid lease. Otherwise fail or expire it. Restore station-only processing
  by leaving the current worker and routing policy in place. Do not feed
  cluster archives to scanner capture folders.
- Activation requires #10 admission review (#11 and #12), paired #13
  qualification on target builds, #15 deployed route evidence and #16 ALE
  scope, plus review and registration by the cluster maintainer. No soak
  or enrollment is implied.

## Reproduce locally

```sh
python3 -IB verification/test_bigbrain_queue.py -v
BIGBRAIN_RUNTIME=/path/to/station46/build/runtime BIGBRAIN_BIN=/path/to/bin \
  python3 -IB verification/test_bigbrain_queue.py -v
```

The second command also renders D3S WAV and 600S FLAC fixtures, plans them,
exports each attempt, executes the v3 worker in a subprocess and verifies
the published bytes, assurance and retry receipt. Use the strict
[Modem #52](https://github.com/Alex-Pennington/mARScom-modem/pull/52) driver
and checker with the revised Station #46 runtime. The first command skips
both real-worker tests. Separate processes synchronize
on a barrier and race for one input. The test terminates the winner, advances
a simulated controller clock, retries and drops an acknowledgment. Other
cases inject ENOSPC, an absent or wrong store, a crash before rename and
after rename, stale attempts during copying, an impostor result, traversal,
symlinks, false live matches, missing tail evidence, inconsistent loss
counts, damaged audio containers and an empty-result claim. The tests
recompute digests after changing the reports to exercise the evidence checks.
No worker or station address is needed.
