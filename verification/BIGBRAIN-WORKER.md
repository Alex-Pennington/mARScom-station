# BIGBRAIN worker setup, limits and operations

**Proposal for review, mARScom #14.** Nothing here is installed. There is no
playbook, inventory entry, job file or submission. Cluster maintainer review and
the owner's go for a pilot come first. The #13 profile is qualified on hosted
runners only. Items marked **WAITS FOR TARGET QUALIFICATION** need it on the
target boards. The ownership rules are in [BIGBRAIN.md](BIGBRAIN.md).

## Fit with the existing controller

Use one controller, its FIFO and its private Ansible inventory, as in the cluster's
[management guide](https://github.com/Alex-Pennington/greybeard-pi-cluster/blob/main/MANAGEMENT.md).
The adapter is new reviewed code on that controller. The present routes do not
take this workload as they stand:

- A general-runner job file is public and its receipt is a test result. A BIGBRAIN
  bundle holds received message bytes. The adapter needs a private return path to
  the controller's drop.
- Private task input is arm64 only, at most 128 MiB.
- A Pi task has no memory cgroup and no filesystem confinement.
- The x86 slot limits are one core and `MemoryMax=512M`. A 60 s input fits under
  that figure in the measurements below, taken before the 110D and Appendix C
  check joined the worker. A 300 s input does not.
- No task may be projected to run longer than one hour, and each job states its
  measured peak memory.

## Setup through Ansible

A role for the named adapter does these steps. Use generic host aliases from the
private inventory.

1. Create a dedicated unprivileged account, `bbworker`, with no sudo, no login
   password and no access to the ledger, archive, keys or station configuration.
2. Install `python3`, NumPy, SciPy, pyserial and libsndfile at one pinned version
   per architecture. The profile digest covers the Python, NumPy and SciPy
   versions, so a differing host produces a different job.
3. Install the qualified runtime and binaries root-owned and read-only. Verify
   their digests, then run `bigbrain.py --plan` on a synthetic input and require
   the approved profile digest. **WAITS FOR TARGET QUALIFICATION.**
4. Create a local scratch directory, 0700, owned by the account. Use no shared
   filesystem.
5. For each attempt the controller copies the export package to a new private
   directory, runs one transient unit, pulls `out/result` into its own drop and
   removes the attempt directory. The worker never receives archive credentials.
6. Admit a host only after a synthetic smoke job publishes and its bytes match.

Run each attempt as one transient unit:

```sh
systemd-run --wait --pipe --collect --unit="$unit" --uid=bbworker --gid=bbworker \
  -p CPUQuota=200% -p MemoryMax="$cap" -p MemorySwapMax=0 -p TasksMax=64 \
  -p Nice=19 -p RuntimeMaxSec=3600 \
  -E OMP_NUM_THREADS=1 -E OPENBLAS_NUM_THREADS=1 \
  /usr/bin/python3 -IB "$runtime/tools/bigbrain.py" "$attempt/audio.$format" \
  --site "$site" --bin-dir "$bin" --out "$attempt/out/result"
```

The unit is required. Keep the default `KillMode=control-group`. In the fault test,
`SIGKILL` of the worker process alone left five decoder processes running after
each kill. Killing the main process of a unit left none. Stop an attempt with
`systemctl stop`, never with a signal to one process.

## Resource limits

Measured on hosted runners, two-core quota, scratch on tmpfs, synthetic audio with
low noise. Values are the range over x86_64 and arm64. Memory is the unit's cgroup
peak and includes scratch pages. Scratch is sampled, so a short spike can be missed.

| Input | Wall time | Peak memory | Scratch high water | Tasks | Bundle |
| --- | --- | --- | --- | --- | --- |
| 60 s scanner WAV | 34-65 s | 378-379 MB | 48 MB | 8 | 5 KB |
| 60 s radio FLAC | 22-33 s | 423-445 MB | 47-50 MB | 9 | 5 KB |
| 300 s scanner WAV | 85-118 s | 1.56-1.65 GB | 240 MB | 8 | 5 KB |
| 300 s radio FLAC | 86-118 s | 1.64-1.73 GB | 251 MB | 9 | 5 KB |

These rows were measured before the 110D and Appendix C re-encode check joined
the worker. The `real-decoders` jobs measure the same inputs with it and store
the figures in their `summary.json` artifacts.

With the check, one 300 s input each as WAV and as FLAC, same unit limits and
`MemoryMax=2G`. Every run fitted and published. Values are the range over both
formats and architectures.

| Bursts in the 300 s input | Wall time | Peak memory | Scratch high water | Tasks |
| --- | --- | --- | --- | --- |
| D3S, 2.6 s | 88-140 s | 1.57-1.66 GB | 240-241 MB | 8 |
| C3200S, 1.7 s | 88-138 s | 1.57-1.63 GB | 240-241 MB | 8 |
| D3S and C3200S | 89-142 s | 1.57-1.63 GB | 240-241 MB | 8 |
| WID0 long, 1500 bytes, 163 s | 284-340 s | 1.62-1.71 GB | 240-243 MB | 8 |

- A 1 GiB cap kills both 300 s inputs. A 24 MiB cap kills a 60 s input. Each
  leaves no bundle.
- Use `MemoryMax=2G` for inputs up to 300 s, and never more than 60% of the
  host's measured available memory. The highest peak, 1.71 GB, leaves about 20%.
- Require free scratch of 1 MiB per second of audio plus the input size before a
  claim. A full scratch leaves no bundle.
- Defer longer inputs. They are not measured here.
- Bundles here carry short fixtures. The controller limit is 1 GiB per bundle and
  16 MiB per manifest or detailed report.
- Lease 4,500 s, unit deadline 3,600 s, three attempts, one job per host at pilot.

These numbers size a pilot. They are not capacity figures. **WAITS FOR TARGET QUALIFICATION** for
runs of the qualified profile on the target boards and on real recordings.

## Queue metrics and alerts

`Queue.metrics()` returns `queued`, `leased`, `publishing`, `done`, `failed`,
`attempts`, `expired`, `oldest_s` and `paused`.

| Alert | Condition | Action |
| --- | --- | --- |
| Failed jobs | `failed` rises | Read the unit's journal. Do not reset the row. |
| Expired leases | `expired` > 0 | Check the worker and the controller clock. |
| Stuck publication | `publishing` > 0 across two samples | Check the store, then run `recover()`. |
| Backlog | `oldest_s` rises while `done` does not | Check admission and capacity. |
| Paused | `paused` outside a drain | Find who paused. |

The adapter collects what `metrics()` does not: store mount identity, free space
on the ledger, store and scratch disks, the count of hidden `.incoming-*`
directories, attempts by host, peak memory, wall time and the profile digest.

## Recovery

Run `recover()` before issuing a lease.

- **Store absent or wrong.** `claim` and `recover` fail. Mount the correct store
  and run `recover()` again.
- **Job stays `publishing`.** `recover()` finishes every intent it can, then raises
  with the ID and reason of each one it cannot. A missing or conflicting stage keeps
  its job in `publishing`, for example after a lazy unmount and a replacement store.
  Mount the original store and run `recover()`. There is no command to requeue such
  a job. Investigate by hand. Never edit the ledger or the store to force it.
- **Hidden `.incoming-*` directory.** A controller killed before the publish intent
  leaves one. Pause, stop every publisher, and move aside each one that no
  `temp` column in the ledger names. Keep it until reviewed.

## Stop, drain and rollback

1. **Stop new work.** Stop submissions. Call `pause()`.
2. **Drain.** Wait until `leased` and `publishing` are 0. Running units finish and
   publish.
3. **Stop now.** Call `pause(fence=True)`, then `systemctl stop` each attempt unit.
   A late result from a fenced lease is refused. A job on its third attempt
   becomes `failed`.
4. **Roll back.** Disable the adapter. Keep the ledger, input copies, store,
   receipts and worker journals. Remove attempt directories on workers. Station
   decoding does not change, so there is nothing to restore on a station.
5. **Return.** Run `recover()`, check the store identity and profile, then
   `pause(False)`.

The queue deletes no input. Retention of input copies needs its own decision.
