# Test harness: targets that run alone or in series

One entry point, `tools/harness.py`, runs any test target alone or with what it needs first. The targets and their
needs are in `tools/harness_targets.json`; `tests/test_harness.py` (in T0) holds that file to the code it names.

## Commands

    python3 -I tools/harness.py list
    python3 -I tools/harness.py plan NAME... [--chain] [--stations] [--remote]
    python3 -I tools/harness.py plan [--remote] [--stations] (--base REF [--head REF] | --paths FILE...)
    python3 -I tools/harness.py run NAME... [--unit-workers N] [--no-reuse] [--chain] [--stations] [--slot gate|worker|choice6] [--remote]
    python3 -I tools/harness.py select (--base REF [--head REF] | --paths FILE...) [--stations]
    python3 -I tools/harness.py gate [--unit-workers N] [--no-reuse] (--base REF [--head REF] | --paths FILE...) [--stations] [--slot ...] [--remote]

Preview a gate before pass reuse with `python3 -I tools/harness.py plan --paths tools/harness.py`.
A full gate finishes T0, runs the units, then starts T1. With `plan --remote --paths tools/harness.py`
the preview shows this sequence on one fresh do-compute c-8 alongside the local station-table check.
The local unit pool defaults to three processes, capped at the host CPU count. Set
`GALE_UNIT_WORKERS` or pass `--unit-workers N` (a positive integer) before `--paths`.
The flag takes precedence. A remote host keeps its own defaults. A unit's wall time
runs from its first file starting to its last file finishing. Times can overlap across targets.

Saga gates run with the load guard on. Before each local unit file starts, the harness checks
the one-minute load average. At or above 5 on hosts with up to six CPUs, or the CPU count
minus one on larger hosts, it retries every second and prints `waiting: load X >= Y` at most
once per minute. Set `GALE_LOAD_LIMIT` to a positive number to override the threshold.
Running units continue, so load can still rise after a launch. For a busy Saga gate, use
`python3 -I tools/harness.py gate --unit-workers 1 --base REF` to limit overlap.

T0 uses the harness worker setting and checks the same host-local load limit before each
check, including checks that share a worker. With neither environment variable set, a direct
`agent_walk.py t0` run keeps four workers and skips the load guard.

The harness passes the effective `GALE_LOAD_LIMIT` to units. Just before starting the
audio-gap stress case, `unit:ale` subtracts the current one-minute load and one CPU
for the stations and relay from that limit. It rounds down, starts at least one busy
process and prints the count. This caps the default of twice the CPU count.
Direct runs and a gate running `unit:ale` on a do-compute host (`ondemand-N`) use
full stress. With `--remote`, units run on that host, so they get full stress too.
An explicit `ALE_GAP_LOAD_PROCS` overrides the count everywhere.

Add `--remote` to `run` or `gate` to send all selected T0 checks, units and T1 cases to that host.
For example, `python3 -I tools/harness.py run t0:mode-table unit:harness --remote` runs both there.
Commit changes before running. The host uses Git HEAD, local `third_party/melpe` and Saga’s
`feat/appliance-core`. The launcher selects targets and checks reuse first. The host harness builds
and runs the remaining units and T0 checks with reuse disabled, taking its own test slot when needed.

`bare-plans`, `t1:station-tables` and `--stations` legs keep their usual execution locations and locks.
Selecting only those starts no host. Whole `t1` adds the local table check and passes
`--skip-station-tables` to the remote walk. The harness reports the check separately and requires both parts to pass.

Under `local/test-results/`, the launcher writes the combined `harness/last.json` and `harness/last.txt`,
including individual unit results. T0 walk summaries return to `T0/` or `T0-only/` and T1 walks to
`harness/remote/<target>/`. The worktree's `harness/remote.lock` serializes host use. The harness
deletes the host on exit and cleans up a leftover from the same worktree on the next remote launch.

## The unit group

`units` names every target of kind `unit`. No other level holds them: T0, T1 and T6 do not run them.
Run it from a clean checkout of the candidate. `unit:keying-chain` needs the web build of `t0:build`.

```sh
export MARSCOM_AGENT=agent-1
python3 -I tools/harness.py run t0:build --no-reuse
python3 -I tools/harness.py run units --no-reuse
python3 -I tools/run_record.py show 1             # the run id is the name of the newest file in local/test-results/runs
python3 -I tools/run_record.py verify RUN
```

The run makes one run record, which `verify` checks as it checks a T0 or T1 run. Read the exit code and
the end of the output (also in `local/test-results/harness/last.txt`):

- **NOT COMPLETE** lists each unit file that did not run because something is not there, and what it needs.
  Its target ends NOT RUN and the run ends with exit 2. This is not a pass. Give what it needs, then run
  that target again. The list of what a file needs is `file_needs` in `tools/harness_targets.json`:
  `env:NAME` (a variable that names a file or folder), `rehearsal:VAR:PROGRAM` (a program of
  `scripts/rehearse_sis.sh`) and `user-systemd`.
- **skipped tests** gives the number and each reason. A skipped test does not stop a PASS. Examine the
  reasons. `conformance/test_summary_page.py` needs `GREYBEARD_PI_CLUSTER`, a checkout of greybeard-pi-cluster.

## Appendix D receiver gate

Changes anywhere under `third_party/m110-modem/src/m110d/` select
`t1:110d-channel`. Whole T1 also includes this check. Run it alone with
`python3 -I tools/harness.py run t1:110d-channel --no-reuse`. It uses the T1
modem build and takes about 36 seconds with binaries available. The six
Long bursts cover each modulation family in AWGN and one Poor case at
Table D-LXIV SNRs. These short samples catch regressions.

For the full measurement, run from a clean checkout on saga.

    python3 -I tools/harness.py run t1:110d-full --no-reuse

The target runs locally under `nice -n 19 ionice -c3` with at most four
parallel decodes. It covers all applicable Table
D-LXIV cells plus D.6.4 and D.6.5. On a completed pass or failure, copy
`local/test-results/T1/runs/<run_id>/110d-channel-measurement.log` into
[the Appendix D record](../third_party/m110-modem/docs/110d-appd.md).
Find the run ID in `local/test-results/T1/last.json` and check the
revision and date before copying. A build failure can leave an older
report in place.

## Targets

| Kind | Names | What runs |
|---|---|---|
| local | `bare-plans` | compare channel and service plans with both local station bare sets |
| unit | `unit:ale`, `unit:5066`, ... | the component's `tests/test_*.py` files T0 does not run, each `python3 -I` |
| t0 | `t0:build`, `t0:key-path`, ... | one T0 check: `agent_walk.py t0 --only ID` (neighbours share one call) |
| t1 | `t1:pair`, `t1:appa-tx`, ... | one T1 case: `agent_walk.py t1 --CASE` |
| station | `st:ale`, `st:emcon`, ... | one choice 6 step on Gangleri and Har: `scripts/test-menu.sh steps NAME...` |
| tier | `t0`, `t1` | the whole tier, as before (its result can be reused by Git tree) |

Changes under `plans/channels/**` or `plans/services/**` select `bare-plans`, even alongside a full gate.
Run it alone with `python3 -I tools/harness.py run bare-plans`. It compares every file in both checkout
directories byte for byte with the same relative path under each of
`~/.local/share/greybeard-ale/station-bare-files/{gangleri,har}/`, using the `--fresh` one-master check.
It always runs locally, never reuses a pass and never writes to the bare set. A FAIL lists each stale or
missing copy by station and prints one command to run from the checkout on Saga. If the bare root is
absent, preflight refuses the plan with exit 2.

Components group a part of the appliance across tiers: modem, ale, lqa, 5066, emcon, standing, voice, keying,
radio, scan-clock, rx, core-services, kiosk, harness. Systems are named chains: `roundtrip` (web build, loopback
pair, controller stand), `ale-to-5066` (ALE, 110D, Appendix A and AQC on the bench; the reply-windows stand runs only inside `t1`, which keeps
it as no flag of its own),
`ale-to-5066-air` (the same on the stations), `choice6` (every station step in choice 6's order), and `daily`
(T0 and T1 whole, run once a day and before a milestone).

Alone, a name runs only its own targets. `--chain` runs each target's needs first. The `choice6` list
sets the order. Only station targets have `needs`, with these prerequisites shared by both menu paths.

- `prekey` must pass before scan cleanup can change either station. Both fresh deploys need that cleanup.
  They run independently, so a failed Gangleri deploy still lets Har deploy.
- `t2-both` needs both fresh stations with WWV held. The front end needs the paired T2 check.
- T3 and the independent legs need the prepared front end. No leg uses T3's result.
- `word-label` and `lqa-service` read this run's ALE call. If `ale` fails, both are NOT RUN.
  The other legs can still run.

## Results and the gate

Each target ends PASS, FAIL, HARNESS (the harness broke), REFUSED (inputs missing, a station busy)
or NOT RUN (a prerequisite failed or the run could not continue). Exit 1 on any FAIL, else 5 on any
HARNESS, else 2 on any REFUSED or NOT RUN, else 0. The exit code is the only gate.

The runner retries a bench HARNESS once. A second fault on one target gives no evidence that the
whole harness is broken, so later independent targets continue. A shared setup failure such as a
remote host that could not start still prevents all work requiring it.

The harness and agent_walk share whole-tier passes on clean commits across worktrees.
The harness also records each passing unit target independently. Both use
`~/.local/state/greybeard-ale/passes/<target>/<tree>.json` (or under `$XDG_STATE_HOME`).
Choice 6, the mode matrix, `run` and `gate` reuse T0 and T1 when clean HEAD has the
same Git tree as the recorded PASS. The harness also reuses individual unit passes.
A landing merge can change the commit ID while preserving the tree. A change to any
tracked file invalidates reuse, even when the path map would select unrelated tests.
Shared results print `reused gate pass from <commit> (<run>)` with the tree and original
checkout. Older local summaries require the exact commit. Remote T1 needs a combined
PASS including local station tables. Give `run` or `gate` `--no-reuse` to rerun every selected target.

Preview station work with `python3 -I tools/mode_table.py pick`. The first
rows are untried Gate directions. A failure, including the later failure
in a pinned pass's `wip`, returns only after a matching committed path
changes. The picker compares the recorded revisions to HEAD and to the
harness core ref in `CI_CORE_REPO`. It uses the modem, 5066, ale and voice
components of `tools/harness_targets.json`. A missing comparison prints a
warning and supplies no evidence of a change. The preview shows Later
rows last. They wait until the Gate queue is empty. A row marked
`no runner` needs a station step that records that exact mode and direction.

Run `scripts/test-menu.sh mode-matrix` for picked payload and ARQ directions
or `scripts/test-menu.sh mode-steps` for picked named steps. Neither command
does station setup for an empty group. When both queues are empty, each
command soaks passed directions in its own group. The log and summary
mark the run as `soak`. The summary lists differences under `changed` and
the table stays untouched. Edit `docs/mode-table-deferred.json` to lift
the LINK QUALITY and D8/D9 deferrals. They also apply during soak.

For a repeat run on stations already set up for this checkout, use
`T6_MATRIX_NO_SETUP=1 scripts/test-menu.sh mode-matrix`. Both stations must have
clean tracked files at HEAD and pass manifest verification. The menu checks
deployment and pre-key readiness before the bench tiers and again under the
station lock. It skips scan cleanup, both `--fresh` deploys, T2, the front end
and T3. WWV holds and end cleanup still run. On a deployment mismatch, refresh
the affected station with `--fresh` before retrying.

Add `T6_NO_T0_T1=1` to skip the bench tiers too. That switch also applies to
choice 6. Named `steps` run only the steps requested and have no automatic setup.

## Preconditions by tier

A missing prerequisite stops the selected plan with exit 2. The refusal is the first
and last line, usually the only line. For example,

    REFUSED: remote: no free ondemand host: retry when a host is free

The launcher checks local prerequisites and host availability before starting a host or joining a queue.
Remote T0 and unit prerequisites are checked on the provisioned host before those targets run. A pass reused for this tree needs no new build
inputs. Use `--no-reuse` to check and run everything selected. The menu uses
`python3 -I tools/harness.py preflight t0 t1 --remote --slot choice6` with just
the missing tiers to check the whole bench sequence without starting it.

| Entry | Required before work starts |
|---|---|
| `run`, `gate` | Valid targets or changed paths, `--stations` for explicit station requests, then all selected prerequisites below. Station deployment comes first. Selection notices and reuse messages wait until checks pass. |
| `bare-plans` | The local station bare root on Saga. A stale or missing individual copy remains a failed comparison. |
| Local T0 | The local core ref below, including for partial runs. UI naming, editable, keymap, simplecase and the audit tests require the pinned editable and keymap commits in `~/phoenix_nest_mars`. Web checks need Node, npm, npx and the web lockfile. Stub e2e needs the browser inputs below. The path-map, JITC coverage, harness waits, guide coverage and mode table checks can run without the web tools. |
| Local T1 | One compatible case. An executable core and services directory, supplied by flags or environment, or the local core ref for either missing input. Supplied modem directories must contain the programs in `t1_inputs.MODEM_PROGRAMS` at the top level or under `bin`. Whole T1, WID 0 and Appendix D channel runs also need the three m110d programs. Uncached builds need CMake, g++ and Make. Web cases need the T0 web tools, browser inputs and an existing `dist/index.html` with `--no-build`. |
| T1 exceptions | Power and tuner need no build inputs. Appendix A and WID 0 need only modem inputs. Station tables use only core resolution. `--use-running` skips local core and modem resolution. |
| Remote bench | The configured `core_archive` must advertise `refs/heads/feat/appliance-core`. `do-compute list` must answer and an ondemand number must be free or provably recoverable by this worktree. Unknown owners stay busy. The runner checks again under its host lock. A whole T1 also checks local station-table prerequisites. |
| T2 | Both address variables, a matching checkout and manifest for each selected station, and one common service. The shared state checks cover kiosk, core, SIS, live110a, tables, identity, book, plan, PTT, audio and Har's park. Full T2 adds dummy, ALE (in EMCON since a restart it proves that no ALE answer and no standing grant is on; else it grants on the kiosk), time sync, test drop, voice decoders, front end, storage, recordings and Munin decode. `--preflight-only` uses the shared checks. |
| T3 | The round-trip service context, both addresses, both deployments, npx and installed Playwright, a common service, shared T2 checks and both dummy confirmations before screen setup. |
| Menu 5, 6, 9, 10, matrix and steps | A clean menu checkout current with Saga main, matching deployments, a writable station lock, no engineering takeover or active round trip, functioning core and receive units and no leftover test service. Leading repair steps can replace or clean up state. Choice 5 runs T2. Choice 10 measures idle state. Choice 9, choice 6, the matrix and ordinary steps also run the pre-key read below. |
| Choice 6 and mode matrix | Valid selected modes, then any missing remote T0 and T1 prerequisites unless `T6_NO_T0_T1` selects station work only. Both recheck station state under the lock before setup. |
| Named steps | Known step names. Leading `fresh-gangleri` or `fresh-har` exempts only the deployment being replaced. A leading fresh or scan cleanup skips the pre-key read of the old setup. Choice 6 and the matrix deploy later, so both deployments must match at entry. |
| Engineering | Valid choice, station and options. e1 through e14 check the named deployment, e15 checks both. All take the station lock. e7 through e15 check for an active round trip before takeover or recovery. e16 needs the local log comparison tool and a valid optional time delta, with no station takeover. |

The local core is `saga/feat/appliance-core` in the checkout used by
`tests/ci.py` (`CI_CORE_REPO`, normally `~/phoenix_nest_mars`). Fetch the branch there
if the ref is absent. The separate UI checkout must contain the commits recorded
in `docs/ui-review/{editable,keymap}.json`. If `GALE_CHROME` is set it must be
executable. An existing web dependency tree must include Playwright. An absent
tree or browser cache can be installed after preflight.

### Local scratch on saga

Before launching local children, `gate`, `run`, `preflight` and `scripts/test-menu.sh`
create `$CLAUDE_JOB_DIR/tmp` when the job directory is set, otherwise
`<checkout>/.t/tmp`. They override inherited `TMPDIR`, `TMP` and `TEMP` with that
directory. A path resolving to or below `/tmp`, `/var/tmp` or `/dev/shm` is
refused with exit 2, including through symlinks. Remote targets use their host's scratch.

Each unit file gets a private subdirectory under the same root, accessed through
a short Linux `/proc` alias. Keep test copies and builds under the checkout or job
scratch. For Unix sockets that exceed the 107-byte pathname limit, use a private
directory under `$XDG_RUNTIME_DIR` and remove it when the fixture closes.

### Unit builds

For local units, `preflight` checks selected test files, explicit external programs,
build tools and the local core ref when needed. It accepts a fresh checkout
without built programs. After those checks, `run` and `gate` build the programs
required by the remaining units before running them. Remote units use the same checks and builds on the c-8.
Reused passes and units without binary requirements add no build work.

The harness runs CMake for just the targets in the selected tests' requirements.
It reuses `build/` and `local/modem-build/obj/`, installing the modem programs
into `local/modem-build/bin/`. It calls `scripts/rehearse_sis.sh --build-only`
with the local CI core repository and `saga/feat/appliance-core` for the rehearsal
pair. Local builds outside the slot wait for the same load limit and cap parallel jobs at the
remaining capacity rounded down (at least one), subject to smaller recipe or `GALE_JOBS` limits.
`python3 -I tools/test_slot.py status` lists active builds by checkout and target while the slot stays available.

A failed build reports **FAIL** (exit 1) with the path to
`local/test-results/harness/unit-build-*.log` and its first and last lines.
After a successful build, the harness checks every required executable again.
A missing or non-executable program, including the node used by
`test_arq_ctl.Pair.test_remote_sis`, gives **REFUSED** (exit 2) before any test
can skip for that missing program.

| Target | Programs and lookup |
|---|---|
| `unit:5066` | `s5066-node` and `s5066-channel` under `S5066_BUILD` or `build/` for ARQ, plus the node and channel used by the SIS tests (`S5066_NODE`, `S5066_CHANNEL` or `build/`). Also `ale-link`, `ale-rx`, `m110_lan`, `m110a_rx` and the rehearsal pair below. The first two default to `build/`, the modem programs to `local/modem-build/bin/`. Each accepts its uppercase environment override with hyphens replaced by underscores. |
| `unit:keying-chain` | The rehearsal pair, `ale-link`, `s5066-node` and `s5066-channel` in `build/`, `m110_lan` under `local/modem-build/bin/`, the web build in `apps/gale-web/dist/`, and the user's systemd manager. The case takes T1's ports under T1's lock. Run it before each candidate freeze, not for each small change: `python3 -I tools/harness.py run t0:build`, then `python3 -I tools/harness.py run unit:keying-chain`. It proves that no key order goes out after the station programs restart. |
| `unit:ale` | `ALE_LINK` or `build/ale-link`, and `ale-scan` under `GALE_TEST_BUILD` or `build/`. |
| `unit:ale-rx` | `ale-rx`, `ale_goertzel_test` and `make_ale_wav` in the test build. |
| `unit:modem` | `appc_rx`, `appc_tx` and `appc_test` in the test build, and `m110_lan`, `m110a_rx`, `m110d_rx`, `m110d_tx` and `modem_tx_wav` under `local/modem-build/bin/`. |
| `unit:rx-offline` | `m110d_rx` and `m110d_tx` under `local/modem-build/bin/`, passed to `test_m110d_stream.py` as `M110D_BIN` unless it is set. `BIGBRAIN_BIN` has no default, because its programs come from both builds. Without it two `test_bigbrain.py` cases skip. |
| `unit:radio`, `unit:scan-clock` | `ale-scan` in the test build. Scan-clock also needs `cat_audio_test` and `ale-rx`. |
| `unit:core-services` | `ale-scan` and `ale-engine` under `build/` and the terminal's `GALE_BUILD` if set, `appc_rx` and `appc_tx` in the test build, and the rehearsal pair. |
| `unit:m110-modem-*` | CMake, g++, Make, CTest, NumPy and SciPy before the shared build. |

The rehearsal pair is `appliance-core` and `m110a_tx_file` under
`GALE_REHEARSE_BUILD` (default `~/.cache/greybeard-ale/rehearse`), individually
overridable with `GALE_REHEARSE_CORE` and `GALE_M110A_TX_FILE`.

### Pinned station bisect

On saga, prefix one named station run with `GALE_DEPLOY_COMMIT`. For example,

    GALE_DEPLOY_COMMIT=1fe719bc scripts/test-menu.sh steps fresh-gangleri fresh-har t2-both ale
    GALE_DEPLOY_COMMIT=1fe719bc python3 -I tools/harness.py run st:fresh-gangleri st:fresh-har st:ale --stations

Use a full or unique abbreviated commit SHA on fetched `saga/main`. To test a
parent, resolve it first with `git rev-parse 7a401170^`. Include both fresh
steps to change both stations. A leg without fresh requires both stations
already at that exact commit. The first menu log line gives the full pin and
each step carries `PINNED` and the first twelve digits.

The current harness runs against a temporary detached source checkout on
saga. It removes that checkout on exit. The stations keep the deployed SHA
until the next deploy. To restore main, omit the variable and run
`scripts/test-menu.sh steps fresh-gangleri fresh-har`.

Pinned fresh builds only greybeard-ale. It requires a working current core
and existing station setup. It skips core replacement, database rotation,
setup imports and migrations. Preflight refuses unreviewed store, schema,
map or service changes. The reviewed link/controller versions cover batch 48,
the parents of 7a401170, 0b3105a2 and b22db760, and batch 51b.
The pin is unavailable to numbered choices, daily, gate, remote and bench
runs. Pinned mode results stay local, create no pending rows and cannot be
published. Use a command prefix so the next run inherits no pin.

### Station preflight and waits

`tools/station_read.py --deploy` compares the selected checkouts against HEAD
and runs the T2 manifest verifier concurrently. Unless `GALE_DEPLOY_COMMIT` pins the deployment,
a clean ancestor checkout also qualifies when only `PROGRESS.md` or files under `docs/` changed
and neither station ships or reads any changed file. A mismatch or unreadable
deployment names the station. Use menu choice 2 to refresh both, or choice 3
for Gangleri and 4 for Har.

The station steps of choice 6 and `harness.py run choice6 --stations` start with `prekey` (tools/prekey_check.py): a read-only check of a few
seconds per station. Each core answers on its line API, accepts its installed service tables (`--check-services`) and
passes the T2 preflight (T3's own checks, `agent_walk.py t2 --preflight-only`). With `s5066-air = radio`, a program must
also listen on the `appa-tx` port: without the STANAG 5066 transmitter program each ARQ message fails. A station that fails stops the run before
scan cleanup or any setup, and the output names the station and the check.


Two locks, apart (Alex, 2026-12-11). Each host's bench tiers, T0 and T1, take the test slot (`tools/test_slot.py`): a
run holds it from start to end when any bench target needs it, and everything it starts inherits it. Station legs (the
st: targets, `scripts/test-menu.sh steps` and choice 6's station part) take only the station lock,
`~/t9-station.lock`, and never wait on the test slot, so a bench run never holds up air time. Choice 6 reuses passes for the exact
clean tree before taking the station lock. It runs missing T0 and T1 remotely
with a local station-table check that takes no slot. The summary is `local/test-results/harness/last.json` and `last.txt`.

An unusable slot or queue path refuses before work. A blocked test slot, queue, station lock, port lock, build lock or results lock reports
the resource and elapsed time at least once a minute. The remote runner reports long waits
for the host lock, startup, setup, execution and shutdown the same way.

## Run records

Each run of `harness.py run` or `gate`, and each menu run of choices 6, 9 and 10, `steps`, `mode-matrix` and
`mode-steps`, sends one small file to one git repository. All test computers send to the same place.

```sh
python3 -I tools/run_record.py show        # the newest 20 runs, and each step that did not pass
python3 -I tools/run_record.py show --json             # the same records, for a program
python3 -I tools/run_record.py show --open             # the runs that started and sent no result
python3 -I tools/run_record.py verify RUN              # release, pins and evidence of a run of this checkout
python3 -I tools/run_record.py show --suite COMMIT     # the runs of one suite commit
python3 -I tools/run_record.py where       # the results repository that this computer uses
python3 -I tools/run_record.py send        # send the records that wait here
```

The estate authority makes the repository one time on Saga: an empty bare repository `mARScom-results.git` with the
branch `main`, beside the other bare repositories. The users that run tests can push to it. Until it is there, each
record stays on its own computer.

| Computer | Address |
|---|---|
| Saga | Found without a setting: `mARScom-results.git` in `MARSCOM_BARE_REPOS` (default `/opt/repos`) |
| Another test computer | Set `MARSCOM_RESULTS` to the git address of that repository |
| Several agents | Set `MARSCOM_AGENT` to a different name for each, for example `agent-2` |
| No sending | Set `MARSCOM_RESULTS=off` |

- **What a record holds:** the kind of run, the times, the exit code, the suite commit, and the id, exit code and
  seconds of each step. The stations are `a` and `b`.
- **What it never holds:** free text, thus no call, frequency, address or failure reason. Those stay in the log.
- **When it is sent:** at the start, as `STARTED` (at most 3 seconds), and again after the run ended and the stations
  are safe (at most 6 seconds). Both together take 10 seconds at most. The second send replaces the first. Only a run
  or a gate sends, and its lines go to stderr.
- **`STARTED` says only that a run began.** The computer can have stopped since. It does not say that a test runs now, and
  it reserves nothing. Only the station lock decides who can use a station, and no program reads the records to decide.
- **Which release was tested:** the record has the commits and trees of the paired release and the nine component pins,
  from the receipt that `prepare-suite.sh` puts beside the station checkout. `tied` is true only when the checkout was
  exactly that release at the start and at the end.
- **The original evidence stays on the test computer,** in `local/test-results`, because a log can hold calls and
  frequencies. `local/test-results/runs/RUN/evidence.sha256` lists each file that the run wrote in
  `local/test-results`, `local/test-menu`, `local/fresh`, `local/prekey` and the step folders `local/*-leg`. A text
  result (`.log`, `.txt`, `.json`, `.jsonl`, `.md`, `.out`, `.err`) is listed with its sha256. Each other file is listed
  with its size and time of change, and is never opened, so that a recording is never hashed. The text files that a
  later run replaces (`last.*`, `prev.*`, `preflight.*`) are copied there, and the list names the copies. The record has the sha256 of the list. All runs of a checkout add rows to
  one table, `local/test-results/modes/rows.jsonl`. `verify` accepts rows that were added to it after the run, and says how
  many. It fails when a row of the run itself was changed, moved or removed. When two separate runs of one
  checkout overlap, the evidence is `null`, because it cannot be known which run wrote a file.
- **No answer from the repository:** the record waits in `local/test-results/runs/`, and the next run sends it. A send
  that fails prints a line. It does not change the exit code of the run.
- **A run that died:** the next run from the same checkout sends it as `UNKNOWN`, exit 3, with the steps that it ended.
- **A run inside a run:** its record names its `parent`. The outer run sends both.

`show` gives its faults on stderr and exits 0, 2 with no repository, or 3 when a record cannot be read.

The steps of a menu run are read from the last `== steps` list of its log, one row for each line. A name with the
form of a call, a frequency or an address is shown as `withheld`, and a second equal name gets a number. A run with no such list, for example
`mode-matrix`, shows `steps not known`. A remote host does not send. Its results come back to the run that started it.

## Last run by mode

[The mode table](mode-table.md) shows the recorded result for each mode and direction.
Its [JSONL source](mode-table.jsonl) keeps one object per row.
A is Gangleri or stand A. B is Har or stand B. The radio pair identifies which
ran the test. The direction follows the initiating send, including its receipt
checks. A self-receive test updates only `self`. A plain 110A mode is non-ARQ.
The prefix `ARQ` names a 5066 check. A voice send updates the codec and any
separately offered payload mode it uses. No service offers 600V/600H,
1200V/1200H or 2400V as payloads. MIL-STD-188-110B §5.3.2.3.7.2.1,
Table XV reserves the first two pairs’ designations for application-specific
use and assigns 2400 secure voice its own short-interleave designation. The bundled Appendix D modem offers 3 kHz. Wider signals share
one exclusion per direction for the current SSB pair, citing measurement #131.

```sh
python3 -I tools/mode_table.py print
python3 -I tools/mode_table.py import path/to/seed.json
python3 -I tools/mode_table.py import path/to/seed-v2.tsv
python3 -I tools/mode_table.py sync
python3 -I tools/harness.py run t0:mode-table
```

Use `sync` after adding a mode. It adds missing rows without changing existing
results. Every tracked table write regenerates the Markdown. T0 checks coverage and compares
the generated Markdown byte for byte without repairing either file.
The historical TSV import retains `core_evidence` and reports modes unique to
each source. A NEVER SENT entry marks both on-air directions as NOT RUN
unless a dated result exists. Import also takes a JSON array
with the table's field names. Each result needs an ISO UTC timestamp ending in
`Z`, both commit hashes, a radio pair and a `path:line` citation. Set `cause`
to null for PASS and to the recorded reason for FAIL or LINK QUALITY (#190).
By default only a strictly newer timestamp replaces a result. Alex ruled on
LINK QUALITY in #236.

> if a test passed once its recorded in to the skywaves table. it never gets reversed for a link quality fail later.

Alex added this rule on 2026-12-14.

> if it passed on one commit and failed on another keep the PASS pinned to that commit as a record , the agents working on that should have it as a WIP.  if they stop work on it then that goes in the records as a FIAL

A PASS keeps its original commits, time and citation. The newest later FAIL
goes in `wip`. The table counts that row as PASS and reports WIP separately.
LINK QUALITY changes neither record. A PASS after the failure clears WIP.
When work stops, promote the saved failure with its original evidence.

```sh
python3 -I tools/mode_table.py stop-wip 'ARQ 75S' 'A>B'
```

The command refuses rows without WIP. Quote the direction to prevent shell
redirection.

### Reviewing silent payload failures (#190)

During the matrix, a keyed send with a missing decode and an empty receiver
window can count as LINK QUALITY when the same waveform appeared earlier
in the run and the logged modem process stayed alive through the window.
An unproved miss stays FAIL. The matrix does not retry it automatically.

Preview a review from the runner checkout that holds the original citations.

```sh
python3 -I tools/link_quality.py rejudge --since 2026-12-14T00:00:00Z --exclude D8S,D8M,D8L
```

The default is `--dry-run`. Add `--apply` to update the JSONL and Markdown.
Use bare mode names in the exclusion list. The q10 D8 through D12 failures
remain on hold pending a decoder check for each WID. Review needs the
original local sender marks and window, plus earlier and later bursts of
the same waveform in one receiver decoder run. Older citations lacking
that evidence stay FAIL. Review preserves the test time and citation.

Station legs read the sending station's deploy manifest. T1 uses the resolved
core revision. For a supplied binary without revision metadata, set
`GALE_CORE_COMMIT` to its source hash. Modem-only loopback uses no core, so
its core field is null. The harness saves masked verdicts under
`local/test-results/modes/`. Ordinary `harness.py run` and standalone mode
checks update the tracked JSONL and Markdown in the runner checkout.
The change is visible to Git and can affect clean-tree pass reuse. The menu
accepts an unstaged table update if it passes validation.

`harness.py gate` (including `--remote`) and `harness.py run --no-table`
append results to the ignored `local/test-results/modes/rows.jsonl` instead.
This keeps the landing worktree clean. A candidate commit may never reach
main, and its cited logs disappear when the worktree is removed.

### Publishing a run

The menu publishes choices 6 and 9, the matrix and named steps automatically.
It groups local citations by run ID, merges the results in a separate
worktree based on saga/main and pushes only `results/<run-id>` to saga.
The commit includes changed table files and `docs/runs/<run-id>.json`
with counts, exit status and the local menu log path. The next run starts
on the same checkout with no menu results staged or pending. Pinned and
no-table runs stay local. A publication failure returns exit 5 and leaves
the local evidence in `local/test-results/modes/<run-id>/`.

For standalone runs that updated the tracked table, the runner calls `python3 -I tools/mode_table.py publish`.
Each tracked recording leaves a summary in the ignored `local/test-results/modes/pending/` directory.
The publisher reads the tracked JSONL and pending summaries, fetches saga/main
and creates a separate worktree under `.claude/worktrees`.
It combines both tables by mode and direction, applies the table rules above,
and pushes the two table files and one `docs/runs/<run-id>.json` per recording
on a new `table/<UTC stamp>` branch. The ID is the local citation UUID.
Each summary lists the tested commit(s), UTC interval, test kind, counts by
family and direction, and mode/direction pairs by outcome. Repeated attempts
count separately, including misses hidden by an earlier PASS. Self-decodes
have their own direction. Raw logs stay local. Publication requires a pending
summary and refuses existing IDs. The mode-table gate validates the summaries.
After a successful push, it clears the published summaries from pending and
restores only `docs/mode-table.jsonl` and
`docs/mode-table.md` to the runner’s `HEAD` in both the index and working tree.
It reports the number of rows added or updated relative to `saga/main`,
the branch, the commit and confirmation that the table was restored.
If the push fails, it exits non-zero and leaves both files intact for a retry.
A dated result beats an undated placeholder. Equal timestamps keep the
destination row.

The landing coordinator configures the `modetable` merge driver named in
`.gitattributes` once per repository.

```sh
git config merge.modetable.driver 'python3 -I tools/mode_table.py merge %O %A %B'
```

The driver writes the union of the three JSONL inputs to the current side
(`%A`). The driver, `sync` and `publish` discard rows for unoffered mode and
direction pairs only when the result is blank or `NOT RUN`. They keep all other
results for those pairs, and `check` names each pair for human review.
If concurrent updates conflict in Markdown, regenerate it with
`python3 -I tools/mode_table.py sync` after resolving the JSONL, then stage
both files. The coordinator gates the table branch with
`python3 -I tools/harness.py gate --base saga/main` (selects `t0:mode-table`)
and merges the passing branch with `git merge --no-ff`.

## Station targets

Station targets require `--stations` and saga main. The harness sends consecutive steps to
`scripts/test-menu.sh steps` in one call under the station lock. The menu enforces prerequisites
within that call. Full menu choice 6 also gates station work on T0 and T1.

From T3 onward, both menu paths log a failed step by name, mark a HARNESS step known broken,
and run `station_read.py --in-run` after either FAIL or HARNESS. Independent legs continue if
the stations still match the deployed state. A failed state check or station refusal stops the
sequence. Cleanup turns off EMCON, ALE answers and grants and releases WWV on exit. The harness
keeps the station verdict because retrying a single step after cleanup would lose the original
setup and any evidence from that run's ALE call.

## Path map

`select` maps each changed path to the targets whose `paths` globs match it, plus the files a target runs (a unit
target's `tests/test_X.py` also maps `tools/X.py`). A path in `no_tests` (roadmap, other plans, results, docs not mapped
elsewhere) runs nothing. A match in `run_everything`, such as `tools/harness.py`, selects `t0`, `t1` and every
target of kind `unit`. The harness batches independent units for parallel execution. An unmapped path
adds `t0` and `t1` while keeping units selected by other paths. Both cases add `choice6` only with
`--stations`.
The `t0:path-map` check lists every tracked path without a target or an entry in either manifest list and fails
once if it finds any. A broad check alone does not cover a path. `gate` runs what `select` picks. A change merges when
`gate --base saga/main` exits 0 (ROADMAP, Landing order, Alex 2026-12-11).
Alex, 2026-12-15, "Allow narrow re-check": when a gate goes red and the fix's paths map to no T1 input
(`select --paths` shows no `t1` target), the merge reruns only the failed targets plus `t0` instead of the
full gate.

For vendored trees with C++ tests or top-level CMake test registrations, every path mapped to a T1 target
also needs a unit target. This catches changes that would otherwise run only the appliance integration cases.

## Vendored M110 modem

`python3 -I tools/harness.py run unit:m110-modem` runs four unit targets together. Each can also run alone.
The first process builds Release in a fresh batch directory under `TMPDIR`. The others wait for that build,
then run CTest with separate logs. Under the harness the build respects the worker cap, each
group runs one CTest case at a time, and M75 sweeps and 110D interop use one worker each.
The non-LAN groups run at lower CPU priority
to protect carrier timing. Install NumPy and SciPy for the harness Python interpreter. Each group checks
its registered case count before running so a missing dependency cannot silently reduce coverage.

| Target | Cases | Tests |
|---|---:|---|
| `unit:m110-modem-rx` | 15 | `test_appd_preamble`, `test_serial_acquisition`, `test_sample_source`, `test_iq_file_source`, `test_iq_loopback`, `test_late_start`, `test_signal_end`, `test_block_gate`, `test_grid_step`, `test_dfe_context`, `test_multipath_acq`, `test_preamble_frames`, `test_table_xi_modes`, `hfchansim_freq_tones`, `hfchansim_freq_loopback` |
| `unit:m110-modem-tx` | 15 | `test_modem_tx`, `harris_tx_loopback`, `tx_loopback_rrc`, `tx_loopback_rrc_4800S`, `tx_loopback_rect`, `tx_loopback_lengths`, `tx_loopback_drift`, `rx_end_fade`, `tx_noise_gate`, `server_output_dir`, `appd_interop_quick`, `harris_melpe_scorer`, `test_melp_synth`, `melp_synth_cli`, `test_stanag4591_tables` |
| `unit:m110-modem-m75` | 9 | `test_m75`, `m75_fading_check`, `m75_awgn`, `m75_watterson_poor`, `m75_iq`, `m75_iq_lowsnr`, `m75_4415_awgn`, `m75_4415_doppler`, `m75_4415_interference` |
| `unit:m110-modem-lan` | 6 | `test_appa_proto`, `appa_rx_block_errors`, `appa_lan_dte`, `appa_rx_stream`, `appa_lan_75`, `appa_lan_110d` |

`rx_reencode_window` exceeded the harness’s 900-second unit budget including the build, even when
started immediately after compilation. It remains available separately in the modem’s CTest suite.

The checkout has metadata only in `release/examples/refrence_pcm`. These 15 cases require the missing
MS-DMT `tx_*.pcm` recordings and are absent from the selection in `tools/m110_modem.py`.

- `test_preamble_countdown`, `test_mode_detect`, `test_decode_quality`, `iq_frontend_vs_scipy`
- `iq_600S_auto_15dB_p15Hz_lead2.3`, `iq_600S_10dB_m15Hz_lead0.01`, `iq_150S_auto_6dB_m15Hz_lead0.7`,
  `iq_1200S_auto_12dB_p10Hz_lead1.1_stdin`, `iq_600L_auto_10dB_m7.6Hz_lead3.05`,
  `iq_2400L_auto_20dB_p15Hz_lead0.5`, `iq_300S_ppm_7MHz`
- `iq_sweep_mistune`, `iq_sweep_snr`, `iq_sweep_snr_1200S`, `iq_sweep_start`

### Engineering e17 · bidirectional modem payloads

The bench lead runs this on the assembled pair only, with the usual station authorization, dummy loads, ready check, exclusive menu lock and engineering takeover. Both stations must run the same candidate. Confirm the selected modes in both opted-in payload tables and the approved shared label before starting. The wrapper does not select a frequency, change a table or grant transmit authority.

```sh
scripts/test-menu.sh e17 --payload 1200S C3200S D3S --count 1
scripts/test-menu.sh e17 --payload 600S --seconds 600 --cross gangleri
```

Choose one bound. Count is full rounds. Seconds includes setup, and gates or a deadline can refuse a burst. Cleanup can extend past the window. By default Har keys first, followed by Gangleri for each mode. A single --cross value names the keyer. Use station mode names (D1U for Appendix D ultra-short). Each station enters the engineering take-over once, at the start, and stays in it for the whole run: every mode, both directions and every round run inside those two held sessions (`eng_direct.py e17-hold`, one command line per burst on the session's standard input), and both stations leave once at the end through the verified hand-back. The e15 handshake (ready, recording, go, sent) carries over unchanged inside them. Every burst still passes every gate on its own: take-over marker, one-keyer lock, dummy-load interlock, bench service and table check, level, the Pi's own gates on Har, the watchdog and PTT-off confirmation. A refusal, a lost handshake, a driver fault, an unconfirmed unkey (exit 5), SIGINT or SIGTERM stops the run, unkeys, and leaves both stations. The take-over's 60 minute ceiling is lifted for the e17 held session only, on Alex's ruling of 2026-12-19 ("Lift it for e17"): e17 asks for the soak's own budget (`--seconds` plus one burst, or `--count` bursts at 900 s each) plus a 900 s cleanup margin, at most 7 days, through `eng_takeover.py enter --stdin --ceiling-s N`. Every other caller and choice keeps 60 minutes, and the heartbeat, stale-heartbeat and caller-connection guards are unchanged. A fresh marker ties each decode to its send. Har keeps its Pi gates. Gangleri uses its held port. The opposite station must have its own receive-only scanner and rsp2-record. No DRAWS RTP or self-capture fallback is used.

The controller prints JSON per attempt with mode, direction, exact and exit. True requires the expected mode, successful termination and byte equality. False is a completed mismatch. Null means no reliable measurement. A mismatch makes the final exit 1. A refusal, lost handshake, driver fault or unconfirmed unkey stops the run. Exit 5 requires immediate operator attention. Keep local logs private. Only share sanitized result lines via mARScom #1. File preflight, dummy-load coupling and calibrated conformance are distinct evidence classes.

#### Private e17 evidence

Match the short JSON line to both stations by its random `burst` ID. The two private `local/eng/<UTC>/result.json` files are also appended to the existing eng-direct results stream. Keep them under station access controls. Export only sanitized summaries. Preserve failed attempts. Exact false is a red measurement even when the capture operation itself exited normally.

* **TX** records requested digital drive, source WAV peak, playback-rate peak and RMS dBFS, audio duration, PTT timing and available Pi player/lead timestamps. CAT samples retain F7 PO, PTT and high SWR, BD PWR, ALC, SWR and MOD, raw reply, read interval and available Pi sample time. Peaks use keyed samples. The existing burst_meta rollup uses median PO with PWR fallback. Keep the two native readings distinct. They are bars, not watts or calibrated SWR. High SWR stops further attempts after the current gate returns. The engineering watchdog and interlocks remain in charge.
* **RX** records the opposite radio's E7 status, S-meter bars and squelch only when its dial matches the SDR channel. The driver never retunes it. S-meter bars are not dBm. The SDR independently supplies gain reduction, LNA, antenna, AGC, sample rate, loss, gaps, overloads and clipping. The recorder stops deliberately after the tail. A false complete flag can reflect this stop. The analysis rejects lost samples or clipping. Audio floor (first second), window RMS, peak, and where UTC permits, keyed-window level and estimated SNR use the signal before normalization. UTC association depends on clock alignment. Retain both clock offsets.
* **Decoder** records available quality, SNR, acquisition, offset, clock drift, equalization, EVM, probe, block and re-encode measurements alongside sync, termination, length, errors on comparable bytes, and elapsed analysis time. Re-encode error counts differ from payload BER. For 110A it also records, even when the decode is rejected, what `m110a_rx` printed: preambles found and decoded, the reported message's mode, success, EOM, bytes, start and end, SNR, quality and error text, so a missed preamble (`preambles` 0) reads differently from a detected, rejected decode. No raw message or absolute tuning is required in the result line.
* **Missing data** stays missing. Check cat.status, reason, failures and sample timestamps. A short burst may yield no keyed reading. The Pi TX meter requires an enabled, usable held connection and supported model. No raw CAT fallback, power-setting guess, EEPROM dump or replacement for a missing sensor is used. CAT is sampled on a separate observer with a half-second pause between reads. It cannot issue PTT or heartbeat. Only the bench can confirm live meter availability and calibration.
