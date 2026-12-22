# Progress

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
