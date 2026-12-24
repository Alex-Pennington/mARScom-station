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
   digests. A decoded 110D or Appendix C burst under a profile that carries
   `reencode_serial.py` needs that check's record: exit 0, the payload's length
   and digest prefix, and a known verdict. It is `real` only when every byte is
   verified and every numbered block is `real`. A `content wrong` burst is
   withheld. Without the program in the profile, a burst with no record is
   `UNVERIFIED`. It checks each ALE word, its end sample and time, and the line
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
   committing `done`. Commit only while the configured store path still names
   the directory that received the publication, so a lazy unmount leaves the job
   in `publishing`. An unmount between that check and the commit is not covered.
   Return that hash as the receipt only after commit.
   Replaying the same acknowledgment returns the same hash. A conflicting
   result never replaces an existing directory.

The ledger and input spool require a private local Linux filesystem, SQLite
with full sync, and one trusted controller. Use separate owner-only (0700)
roots for the ledger and pre-provisioned archive, 0600 for files, umask 077.
Require directory fsync, stable mount identity and same-filesystem atomic
rename on the archive. Validate these on the intended store before approval.
The fault test uses ext4 on loop devices. A store marker verifies identity only. Transport trust and a reviewed worker
image are still required. A manifest cannot prove that a decoder actually ran.

**Known limit.** An altered byte in an Appendix C or 110D payload can stay
listed as `UNVERIFIED`. The check does not call it `real`, but it cannot always
prove it wrong, so the queue does not withhold the file. A consumer must not
treat an `UNVERIFIED` payload as checked. Measured on clean synthetic audio:

- One bit altered at 10 spread positions of a 46-byte payload: D3S gave 6
  `content wrong` and 4 `content not verifiable`; C3200S gave 8 and 2. Both
  architectures gave the same split (`e2e_bigbrain_queue.py` prints it).
- One bit, the first, middle or last byte altered
  ([docs/bigbrain.md](../docs/bigbrain.md)): 46-byte C3200S gave 2 of 4
  `content not verifiable`; 200 and 600 byte C3200S and D3S of 46, 200 and
  1500 bytes gave none.

No altered payload was `real` in either measurement.

## Limits and operations

[BIGBRAIN-WORKER.md](BIGBRAIN-WORKER.md) holds the worker setup, measured resource
limits, metrics, recovery, stop, drain and rollback. The controller limits a
manifest or detailed report to 16 MiB and a returned bundle to 1 GiB. No worker
writes to the live network.

- Activation requires #10 admission review (#11 and #12), paired #13
  qualification on target builds, #15 deployed route evidence and #16 ALE
  scope, plus review and registration by the cluster maintainer. No soak
  or enrollment is implied.

## Tests

The `bigbrain-queue` workflow runs all of them on x86_64 and arm64.

```sh
python3 -IB verification/test_bigbrain_queue.py -v
BIGBRAIN_RUNTIME=/path/to/station/build/runtime BIGBRAIN_BIN=/path/to/bin \
  python3 -IB verification/test_bigbrain_queue.py -v
```

The second command also plans, exports, decodes and publishes a D3S WAV and a
600S FLAC. These tests simulate full disks and missing mounts.
`verification/e2e_bigbrain_queue.py` runs the worker that carries the 110D and
Appendix C check through this queue on each synthetic fixture, including results
the real checker finds wrong, and measures 300 s inputs.

`verification/fault_bigbrain_queue.py` uses real faults: two worker accounts, one
controller, `SIGKILL`, full filesystems, lazy unmounts and replaced stores, and
the real worker and decoders. It needs passwordless sudo and creates accounts,
loop devices and mounts, so it runs only on a disposable virtual machine with
`BBQ_DISPOSABLE=1`. Its only simulation is the controller clock for lease expiry.
It does not cover power loss, a network filesystem, a network transport between
controller and worker, or a full ledger disk.
