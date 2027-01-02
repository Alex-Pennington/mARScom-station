# Idle CPU notice

The kiosk shows **High CPU while idle** and the process name while a notice is active. The notice
clears after the next qualifying low-CPU intervals. The minute sampler reads CPU counters and
writes a local status record with the process name and timestamp.

## Station settings

Set the policy in `~/.config/greybeard-ale/idle-cpu.json` for the user running the health sampler.
Each station has its own policy. Put that station's file in its bare set as
`health/idle-cpu.json` before the next fresh deployment. With the file absent, ordinary
health sampling continues and the notice is unavailable.

| Key | Meaning |
| --- | --- |
| `quiet_cpu_pct` | Measured quiet baseline as a percentage of all CPUs |
| `excess_cpu_pct` | Headroom above that baseline, in percentage points |
| `process_cpu_pct` | Minimum aggregate usage outside the expected roles, as a percentage of one CPU |
| `hold_s` | Required seconds of eligible high samples for the same process name and unit |
| `clear_s` | Required seconds of eligible low samples to clear |
| `expected_units` | Exact unit names for dedicated station processes |
| `expected_names` | Optional exact process names for expected workloads outside dedicated units |
| `controller_socket` | Station controller's local control socket |
| `key_socket` | Local gale-key control socket on stations where gale-key can key |
| `test_units` | System services that run a station test on this station |
| `baseline_follow_s` | Optional. Seconds of counted intervals outside the baseline's band before the sampler takes a new baseline (default 1800) |
| `baseline_max_pct` | Optional. The highest baseline the sampler takes on its own, as a percentage of all CPUs (default 50) |

A sample is high when the aggregate CPU outside expected roles exceeds its floor or when
machine CPU, after deducting mover CPU, reaches the quiet baseline plus headroom. The busiest
process outside expected roles is named when that floor is exceeded. For excess machine load
alone the busiest measured process is named.

The December 4 export gave 31 quiet samples on the one station that then scanned, with median 31.5% and
peak 34.7%, and 59 on the other, with median 5.3% and peak 5.6%. The busiest process
classified as system or other peaked at 1.72% and 0.18% of one CPU respectively.
The aggregate of those roles peaked at 2.36% and 0.18%. Both stations scan since 2026-12-05, when the second
station got its own receiver, so its quiet load changed: its policy is now 21% plus six points,
measured from its samples since 00:00Z on 2026-12-06 (10th percentile 21.0%, median 24.0% of all CPUs). The
other station's policy is 28% plus six points, measured the same way from its samples since 00:00Z on 2026-12-06
(2,003 samples: 10th percentile 28.5%, median 31.4% of all CPUs); its initial calibration was 30%. A starting process floor of 15% of one CPU, a three-minute hold and a two-minute
clear separate the observed quiet distribution from a sustained CPU load. The export had no
sustained anomaly to measure sensitivity against. These values belong in station settings.

A send, batch decode or station test invalidates the interval. The monitor uses start counters
as well as active state, so an operation that finishes between snapshots still counts.
Missing activity evidence, a restarted activity source, or a sampling gap over two minutes
breaks the streak toward raising. While a notice shows, any of these intervals keeps the notice and
pauses its clear count, neither adding to it nor resetting it. Alex, 2026-12-05: "Activity pauses the
count but doesn't wipe a notice already showing. It clears only after 2 quiet low-CPU minutes. A
runaway process stays visible through decodes." The controller identifies flush intervals. In those intervals the sampler
deducts the mover's attributed CPU, including completed flushes, from the machine total and continues measuring other
processes. Station settings should identify dedicated units narrowly so unrelated workloads
within a shared unit still count.

## Deploys

A deploy runs on the station as a bootstrap process over ssh, outside any expected unit. The
sampler recognises the two bootstraps, the `--fresh` deploy's and `deploy_station`'s own, by a
fingerprint of their exact code, never by the name `python3`. A deploy process tree is the
bootstrap and every process below it in sampled parentage. Its processes are left out of the
named processes and their CPU is deducted from the machine total, the same as the mover's.

The sampler records each interval's deploy CPU in the sample as `deployment_cpu_s`. That figure counts
each tree process's own CPU and the CPU of the children it has reaped (the kernel's cutime and
cstime). So a build's short compiler runs that end between two samples are counted, although
no sample ever sees them. A child that ended inside the tree had its earlier CPU counted while
it ran, so that part comes off once and the child is not counted twice.

The deduction can fall short but never runs over. CPU that leaves the tree is not counted: the
bootstrap's own last interval when it exits, and a process that loses its parent and is
adopted outside the tree. The first sample after the sampler is upgraded mid-deploy counts the
tree's own CPU only. Falling short can let a deploy add to the machine total; it never hides
other load. A worker running alongside a deploy, in the same ssh session or not, is outside the
tree, so it still counts toward the floor and is still named.

## Baseline

The quiet baseline follows a sustained step in the station's own load. When a station's own
services change its steady load, for example when a scanner starts, the policy's
`quiet_cpu_pct` goes stale. Without this, the notice would show until a deploy wrote a new policy.

The step still raises the notice after `hold_s`, and the notice names the busiest process. Each
interval that the notice counts, has aggregate CPU outside expected roles under its floor, and
has machine CPU past the band (the baseline plus or minus `excess_cpu_pct`) adds to a run. A
send, decode, station test, sampling gap or unexpected load pauses the run, and does not add to
it or reset it. A counted interval inside the band, or past it on the other side, restarts the
run. When the run covers `baseline_follow_s`, the sampler takes its lower decile as the new
baseline. With the new baseline the notice clears after `clear_s` of low intervals. Load past
`baseline_max_pct` is never taken, so it keeps the notice up and named.

Load outside the expected roles never moves the baseline. Once the baseline has followed,
expected load more than `excess_cpu_pct` over the new steady level raises the notice again and
names the busiest process. Expected load that stays at a higher level for `baseline_follow_s`,
under the ceiling, becomes the next baseline.

The sampler keeps the followed baseline in its state file. It never writes the policy file,
which the deploy owns. Each sample logs the baseline in force as `idle_cpu_quiet_pct`. The
sample that takes a new baseline also logs `idle_cpu_baseline_change` (`from`, `to`, `held_s`)
and writes one line to the journal. A deploy that writes a different policy sets the baseline
back to the policy's `quiet_cpu_pct`. To keep a followed level across deploys, put it in the
station's bare `health/idle-cpu.json`.

## Walks

Use `python3 tools/agent_walk.py t1 --idle-cpu` on the development host. It uses the real
sampler, station controller, core and kiosk with a bounded local load. The bench's short
sample cadence and dwell settings keep this check under a minute.

Choice 10 of scripts/test-menu.sh (Alex, 2026-12-06: "Idle CPU check on its own"; choice 6 no longer runs it)
walks both station kiosks. It refuses while a round trip runs, turns EMCON, ALE answers and standing grants
off on both stations, then uses the
deployed sampler and reads the station policy, runs one low-priority CPU probe per station
in turn, verifies the notice in the core and on screen, stops the probe, then checks
that a fresh sample clears the notice. The step sends no traffic and changes no policy.
