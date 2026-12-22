# Progress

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
