# Progress

## 2026-12-30: setup faults for candidate 9 (#155, #156, #158, #159)

### What changed

- `scripts/install.sh` stage 7: the station screen passes when the browser's connection holds (#158).
- `scripts/install_fresh.sh`: the refusal without the SDRplay driver names the file, version, page and command (#156).
- A normal update downloads sources, npm packages and missing system packages before it moves a source folder (#155).
- Stage 10: a step that an unfinished run made lapse is not new while its confirmation file is the same (#159).
- `fix/apt-update-tries` is merged.

### Verified

- Unit tests on Munin: `test_install_tx` 12, `test_install_download` 30, `test_install_gaps` 41 (3 skipped),
  `test_install_idle_cpu` 6, `test_station_values` 37 OK. `test_install_radio` has the 3 failures and 8 errors of
  the base commit.
- Mint 22.3 virtual machine: a first install; an update with no break; updates with the line gone at a source, at npm
  and at apt, each with `--verify` of the old release at 0, the same command again, and `--verify` of the new one.

### Not run

- A silent or returning line, `--fresh` and a run with nothing to download in a machine.
- A real monitor (#158), a real gale-key and radio (#159), a transmitter on a Pi.

### Limits

- A script that was copied alone does not download first.
- An update that moves sources also downloads `chrony` and `libusb` where they are absent.

## 2026-12-30: a new station call follows the message rules (mARScom-apps#57)

- Change: the guided setup and `station_values.py check` take a new call of 3 to 12 of A-Z, 0-9 and -, with a letter,
  no - first or last, not ALL. A call that the station on the computer already has is kept. The same change is on
  branch `fix/call-rule-c9` of mARScom-apps (core) and mARScom-web (first start screen, UI audit records).
- Checked on Munin in a sandbox, on a patched copy of candidate 8: core `ctest` 82 of 82; web `npm run build` and
  `npx vitest run` 1772 of 1772 with `MARSCOM_STATION` set; `python3 -I tests/test_station_values.py` 39,
  `test_guided_setup.py` 105, `test_install_gaps.py` 37, `test_setup_never_keys.py` 57 (9 skipped),
  `test_no_service_names.py` 13; the UI audit `--check` runs pass.
- Not done: no live install, no station, no T6. Contact calls in the address book stay 2 to 12.

## 2026-12-24: suite targets for the unmapped child files (Refs #52)

- `tools/harness_targets.json` names a target for every child file the suite needs. New cases: `unit:ale-rx`
  and `unit:rx-offline`. `unit:modem` and `unit:harness` gain tests.
- `integration/tests/test_ale_native.py` and `test_modem_native.py` run the child tests that need arguments.
- `tools/harness.py` passes the unit build to `tests/test_m110d_stream.py` as `M110D_BIN`.
- The index must add its `station-files.txt` lines (listed in the PR) in the change that pins this commit.

## 2026-12-22 — station-14-mover-unit (Track A, item A3; Refs #14)

### What changed

- `tools/gale_rx.py`: the recordings mover (flush-buffer) runs in its own transient user unit,
  `gale-rx-mover`, by default, outside the live receiver's cgroup (Nice=19, IOSchedulingClass=idle,
  CPUQuota=50%). New setting `mover-unit`, default `yes`, host env `GALE_RX_MOVER_UNIT`.
  Without systemd-run, on a Popen error, or when systemd-run exits before the worker reports, the
  mover runs as gale-rx's child for `UNIT_RETRY_S` (`mover-unit-unavailable`, `mover-unit-failed`).
  Under `GALE_RX_BACKGROUND_UNITS=yes` the run still defers, and `mover-unit = no` is overridden.
- `mover-unit = no` is the documented opt-out: the mover runs in the live cgroup, as before #14.
- `tests/test_gale_rx.py` (MoverHold: default, opt-out, station override, no systemd-run, unit
  failure back-off, settings), `tests/test_deploy_station.py` (no station unit sets
  GALE_RX_MOVER_UNIT). The fixtures that run a real gale-rx (`tests/test_gale_rx.py`, `tests/rt_stand.py`,
  `tests/test_harness_services.py`) set `mover-unit = no`.
- `docs/rx-scheduler.md` section 7a and the settings table; comments in `scripts/install_rx_sched.sh`.
- Live-unit quotas, nice values, transmit interlocks, deploy maps and example units are unchanged.

### Verified

- Suite harness, fix tree only: index candidate `cand/1222-a3` (50fa73c, station 79f5b62 = bad1e8d
  republished, core 4854d9be, bases 76d5c2b9 and f1e2d40), built with
  `bash prepare-suite.sh a3 <greybeard-ale-public> <phoenix_nest_mars>` (check-candidate and
  test-candidate PASS). Then
  `bash suite-harness.sh a3 run t0:deploy-station-tests t0:untrusted-burst unit:rx unit:core-services unit:controller-layers --unit-workers 1`:
  - `t0:deploy-station-tests` PASS (31.8 s)
  - `t0:untrusted-burst` PASS (0.8 s)
  - `unit:rx`, `unit:core-services`, `unit:controller-layers`: not finished. Stopped during
    their unit build on the coordinator's wrap order.
- Base tree (`cand/1222-base` accd1f2): not built or run, so there is no fix-versus-base comparison.
- Not run: whole T1, because it starts with station_tables, which uses ssh to the stations, and the
  brief forbids station access. A first attempt was stopped during the unit build, before
  station_tables. No ssh was made, and `~/.local/share/greybeard-ale/station-tables` was not created.
- Not run: whole T0. Preflight refuses it with "phoenix_nest_mars lacks 84aa5dd…". The ui-audit check
  needs `~/phoenix_nest_mars`, which is absent on munin. The question is with the coordinator and Alex.
- Before the harness run, in-process with stubbed sibling modules (content_check, sis, ale_ctl):
  `python3 -m unittest tests.test_gale_rx.MoverHold` 15/15 OK, and three mutations caught;
  `tests.test_gale_rx.InstallRender` 6/6 OK.
- `bash -n scripts/install_rx_sched.sh`: exit 0.

### Next

- Run `unit:rx`, `unit:core-services` and `unit:controller-layers` on both the fix and base candidate trees, and compare.
- Decide how whole T0 gets `~/phoenix_nest_mars` on munin, and which T1 cases to run without station access.
- Issue #14 stays open: closing it needs the bench reading of `nr_throttled` (out of scope). PR #51 stays a draft.

## 2026-12-22

Session: pool job `station-37-capture-gaps`. Branch `fix/37-capture-gaps`. Refs #37.

### What changed

- `tools/frames_record.py` (new, started by `tools/t6_record.sh`) takes one kiosk frame a second per station whenever no
  walk's own tap does. It asks `tools/kiosk_shot.py` (new), which runs on the station over ssh, writes no file there and
  presses no key.
- `frames/capture-events.jsonl` in the run directory records each start, stop and gap: event, source, start, end, reason.
  `tools/capture_events.py` (new) holds the format, kept general for #30, #36 and #40.
- `tools/t6_video.py` reads the gaps from that record. A run with no record still has them inferred, and its report says so.
- The kiosk relay serves one client. A node walk does not retry when turned away, so `tools/frames_gate.mjs` (new) holds
  it until the recorder lets go. A Python walk retries by itself.
- `tests/test_frames_record.py` (new) is in `unit:harness` in `tools/harness_targets.json`.

### Merge condition

The mARScom index needs these five lines in `station-files.txt` with this branch's pin. Without them the assembly leaves
the files out silently and `t6_video.py` fails with `No module named 'capture_events'`. Index branch `cand/1222-a2` has them.

    station tests/test_frames_record.py tests/test_frames_record.py
    station tools/capture_events.py tools/capture_events.py
    station tools/frames_gate.mjs tools/frames_gate.mjs
    station tools/frames_record.py tools/frames_record.py
    station tools/kiosk_shot.py tools/kiosk_shot.py

### What was verified

Run by hand in the clone, `python3 -I tests/<file>`, TMPDIR inside the clone:

- `test_frames_record.py`: 14 of 14 pass, in each of 3 simultaneous runs. Fake relay, fake ssh, no station.
- `test_t6_video.py`: 6 of 6 pass. `test_state_tap.py`: 12 of 12 pass.
- `test_frames_tap.py` 2 of 2 and `test_frames_tap_py.py` 4 of 4 pass, only beside `tools/` and
  `apps/gale-web/e2e-roundtrip` taken from this repository's history. In this repository alone both fail, before and after.
- `test_deploy_station.py`: 128 failures and 4 errors, the same counts before and after. `test_harness.py` cannot import
  `agent_walk`, before the change too.
- `bash -n tools/t6_record.sh` and `node --check tools/frames_gate.mjs`: exit 0.

Suite harness (mARScom index): NO fix against base result.

- `prepare-suite.sh` built both trees, base from `cand/1222-base` and fix from `cand/1222-a2`. `check-candidate.py` and
  `test-candidate.py` pass on both.
- `unit:harness`: preflight passes on both trees. The base run was stopped on order after about 20 minutes, mostly waiting
  for the load guard (load above 5 on Gangleri), and reported no result. The fix run never started.
- `t0`: not run. Preflight refuses both trees: `phoenix_nest_mars` is not checked out in the home directory of this host.
- `t1`: not run. Whole `t1` reads both stations' service tables over ssh, and its stands do not belong on a live station.
- No live recorded run. That is the bench lead's.

### What is next

No issue was filed: this job may not change GitHub issues.

- Run `unit:harness`, `t0` and the offline `t1` cases on fix and base, on a host that is not a live station.
- T3 (`gale-roundtrip.service`) is still not captured. Both stations are left alone while it runs, and the gap is recorded.
  Closing it needs a kiosk relay that admits a screenshot-only client (the apps repository). #37 stays open for this.
- A picture can turn a Python walk away for a moment. T2's kiosk check has four tries, so a small chance of a false failure
  remains. Watch for it on the next recorded run.
- The relay and walk behaviour was read from this repository's history. Check it against the current apps repository.
- `suite-harness.sh plan t1` prints only `t1` and does not show its ssh step (`run_station_tables_phase`).

## 2026-12-22

Session: pool job station-41-wwv-thaw, branch fix/41-wwv-thaw. Refs #41.

### What changed

- `tools/gale_rx.py`: `wwv_hold` remembers a decode unit whose `systemctl freeze` failed or timed out, and thaws it
  when the WWV block ends. A failed thaw, at the block's end or at gale-rx's start, is retried every 30 s
  (`WWV_RETRY_S`) until it succeeds or the unit is gone. A failed freeze is retried every 30 s in the block, not on
  every pass of the main loop.
- `tests/test_gale_rx.py`: nine tests in `WwvHold` for both bugs, a gale-rx restart mid-block and a scanner restart
  mid-block.
- `docs/station-controller.md`: the retry rules.

The root cause of the 18 min freeze on Har on 2026-12-19 is unconfirmed. Har's journal was not read. The WWV block may
not have ended: an unconfirmed block runs up to 25 min and gale-rx holds a decode up to 30 min.

### What was verified

- `WwvHold`: 20 of 20 pass. Command: `python3 run.py WwvHold`, where `run.py` is a scratch script, not committed, that
  stubs `content_check`, `sis`, `ale_ctl` and `arq_ctl` and calls `unittest.main(module="test_gale_rx")`. Six of the
  nine new tests fail on the old code. The other three pass on both.
- The rest of `tests/test_gale_rx.py` under the same stubs fails the same tests with and without the change: default
  classes 304 run, 15 failures, 199 errors; the `TEST_PARTS` classes 62 failures, 247 errors, 4 skipped, of 369 run with
  the change and 360 without. This clone lacks the modem and link checkouts, so those results prove little.
- `prepare-suite.sh` on the mARScom index branches `cand/1222-a1` (the change) and `cand/1222-base`: exit 0 for both,
  including `check-candidate.py` and `test-candidate.py`. The two station trees differ only in the three files above.

### What did not run

- `unit:rx`, `unit:radio`, `unit:controller-layers`: started through `suite-harness.sh` on Gangleri for `cand/1222-a1`
  and stopped on order after load waits, during the harness's program build. No test file ran. Nothing started on
  `cand/1222-base`. There is no harness result, fix or base.
- T0: preflight needs `~/phoenix_nest_mars`, which Gangleri lacks. No check ran.
- T1: kept off Gangleri, a live station. Whole T1 also reads both stations over ssh (`tools/station_tables.py`).

### What is next

No issue is filed for these: Gangleri has no `gh`, and the job's brief bars issue changes.

- Run `unit:rx`, `unit:radio`, `unit:controller-layers`, T0 and T1 on `cand/1222-a1` and `cand/1222-base`, on a host
  that is not a live station, before merging.
- Confirm the root cause from Har's journal for 2026-12-19, 19:02 to 19:40 UTC: the `ok=` field of gale-rx's
  `decode-frozen` line at 19:07:53, and ale-scan's "WWV block done" line. Keep #41 open until then.
- `adopt_decoder` in `tools/gale_rx.py` skips the thaw at gale-rx's start when systemctl cannot report the freezer
  state.
- `tools/eng_takeover.py`, "The decode transient", still says gale-rx's stop does not thaw the unit. It does.

## 2026-12-29 - broken and stalled downloads (tyr-marscom worker, download-c8)

### What changed

`scripts/install.sh` and `scripts/install_fresh.sh`: a download that fails for the network is tried again, ends in a
bounded time and says in plain words that the connection broke. npm, apt and git have their own time limits.
`tests/test_install_download.py` covers each rule. `docs/install-from-scratch.md`, "A download that fails", gives the
rules and the times.

Branches, not pushed: `fix/broken-download-c8`, `fix/git-stall-c8`, `fix/apt-stall-c8` (candidate 8), and
`fix/apt-update-tries` (candidate 9: a lost line during `apt-get update` gets the tries once).

### What was verified

- On the tree of the `fix/apt-update-tries` code commit, a clean copy on Munin, `NoNewPrivileges=yes`,
  `python3 -B tests/<name>.py`: `test_install_download` 23 run, OK; `test_install_gaps` 37 run, OK, 3 skipped;
  `test_install_idle_cpu` 6 run, OK; `test_station_values` 36 run, OK, 2 skipped; `test_install_radio` 21 run,
  2 failures and 8 errors, as on the base commit, which lacks a sibling module there.
- `bash -n scripts/install.sh scripts/install_fresh.sh`: exit 0.
- Break cases in Mint 22.3 virtual machines on Munin: the line lost, stalled, or back after 30 s, during the index,
  source, apt and npm downloads; updates of a working station with `install.sh` and with `--fresh`.

### What is next

No issue is filed: the job's brief bars issue changes.

- The normal update moves source checkouts before all downloads are there. The station runs on, and `--verify` of
  the old release then fails until the plain command finishes. `--fresh` downloads all first.
- `--fresh` without an SDRplay driver refuses and names two options, not what file `--sdrplay-run` takes.
- Not run in a machine: a power cut during a download; npm stalled with the final rules (13 minutes is calculated);
  a line that returns after 30 s during a source or apt download with the final rules; downloads of the monitor,
  Pi and receiver parts.
