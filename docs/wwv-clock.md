# The WWV clock in the appliance

ROADMAP.md, landing order item 9. This page says what the WWV clock is, where it runs, what it times, what it does
not time, and how each tier proves it. Each claim cites the file that holds it.

## What it is

- `wwv_live` (phoenix-wwv's pinned program) decodes WWV's 100 Hz time code (NIST SP 250-67, filed at
  `docs/sources/nist-sp250-67.pdf`) from the scanner's I/Q and prints a confirmed `CLOCK` line when it has a fix
  (`src/ale_scan.cpp`, `parse_clock_line`).
- `ale-scan` runs it in a WWV block: the plan's `wwv` line gives the band, the interval and the length
  (`tools/qrg_plan.py --wwv-khz ... --wwv-every-min 240 --wwv-mins 25`). A block ends on the first confirmed fix. A
  block that does not confirm is tried again after `--wwv-retry-mins` (15 min), doubling up to the plan's interval,
  counted from the block's start and never back to back (`src/ale_scan.cpp`; `tests/wwv_block_test.py`, case `retry`). While a block runs the plan's channels inside the WWV tuning span are
  still decoded (`docs/gale-term.md`, "Scanner control"), and a stalled or dead engine link never costs the block its
  clock (`tests/wwv_block_test.py`, cases `stall` and `drop`).
- The fix is written to the scanner's WWV folder: `clock.json`, `clock_history.jsonl`, `anchor.json`, `wwv_live.log`
  (`--wwv-dir`, default `local/wwv`).

## What it times

- The scanner's samples. The host's arrival times are not a clock (the driver's delay wanders by tens of
  milliseconds), so the samples are timed by the radio's sample counter from the last WWV fix
  (`ClockFix::for_block`, `src/scan_common.h`; `docs/integration-plan.md`, "Clock": three fixes over 8.42 h, the
  counter 3.8 ms off one fitted TCXO rate). Every ALE word's time in the word log is that time, and a capture's sidecar names the clock
  it was timed by (`clock`: `wwv` or `host`).
- `scan_status` (the scanner's `status`): `clock` is `wwv` once a fix is held and `host` before; `clock_counter` says
  the sample-counter fix is valid; `wwv_blocks` and `last_wwv_unix` say how many blocks ran and when the last fix came
  (`docs/gale-term.md`, status fields).

## What it does not time

- The host's clock. WWV does not set it. The core's own times, and the stations' key and send times, come from the
  host's clock (NTP, and on a station with a GPS with PPS, the GPS; `docs/gps-pps.md`). The core reports whether the
  scanner's word times come from WWV (`station_health` `clock.set_by`, `wwv.age_s`, `wwv.stale` past 8 h) and logs a
  line when that changes (appliance-core `docs/api.md`, `station_health`; `src/core.cpp`).
- The ALE link's own timing. Timeouts, reply windows and the 5066 timers run on the host's monotonic clock and the audio
  sample count (`docs/ale-link.md`, "Timing from the WWV clock": stage 6 asks for more). The WWV clock does not move
  them.

## What it means for ALE

- A word's time is as good as the last fix. The plan asks for one every 4 h; the health check calls one older than 8 h stale (`tools/ale_health.py`, `--clock-max-h`; the kiosk strip shows it stale).
- A WWV block takes the scanner off the ALE channels outside the WWV tuning span for up to 25 min. A block ends on its first confirmed fix. `--fresh` starts the scanner past its opening block
  (`local/scan/wwv-defer-once`, 30 min), so a scanner just restarted scans ALE at once.
- gale-rx holds new decodes while the scanner is in a block, for at most 30 min
  (`tools/gale_rx.py`, `WWV_HOLD_MAX_S`).

## Where it runs

Both stations run it. `--fresh` removes the `local/scan/wwv-off` file it used to leave (landing order item 9), and the
scanner's launcher then passes no `--no-wwv` (`scripts/ale_scan_gangleri.sh`). `wwv_live` must be at
`~/wwv-live/mbfcf6fa/build/wwv_live` (the launcher's `WWV_LIVE`); where it is absent the scanner runs on the host clock
and `--fresh` warns. A `wwv-off` file an operator wrote stays, and WWV stays off with it. `docs/deploy-station.md`,
step 9, says the rest.

Choice 6 holds WWV blocks off for its run, so no block takes the scanner off the ALE channels mid-test: after each
station's `--fresh` has read the clock, `tools/wwv_hold.py hold` writes `local/scan/wwv-off` (its own text) and restarts
the scanner; the launcher gives `--no-wwv` on every start, so a step that restarts the scanner keeps the hold. The run's
end, pass, fail or signal, runs `tools/wwv_hold.py release`, which removes the file and restarts the scanner past its
opening block. The run's log records each hold and release. A killed run's leftover hold is taken away by the next
`--fresh`.

## Where the operator sees it

The kiosk's status line shows `clock set, WWV <age>` (or `clock not set`, and `WWV sync N min` while a block runs); the
same data is `station_health` `clock` from the core (`apps/gale-web/src/frame/radio-state.ts`, `stripParts`). The
terminal's SYNC cell and `ale_health.py` read the same files.

## How each tier proves it

| Tier | Step | What it shows |
|---|---|---|
| unit | `tests/wwv_block_test.py` | a WWV block keeps the clock first when the engine stalls or drops, and a failed block retries soon |
| unit | `tests/test_wwv_timecode.py` | the time-code decoder |
| unit | `tests/test_fresh_station.py` | `--fresh` turns WWV on, leaves an operator's file, warns where there is no `wwv_live` |
| T1 | `tools/agent_walk.py t1 --wwv-clock` (also in the full T1) | the real `ale-scan` takes a fix from a stand-in `wwv_live`, its status reads `clock wwv` with a block run, and the real core reports the clock as set by WWV |
| choice 6 | each station's `--fresh`, step 8d | `PASS scanner ale-scan.service: ... WWV on, clock <wwv\|host>, <n> WWV blocks run`; the station's own health check flags a missing or old fix (`tools/ale_health.py`) |

The T1 stand-in decodes no signal. That a real `wwv_live` finds a fix on the air is shown on the stations by `clock`
reading `wwv` and `wwv_blocks` rising, which `--fresh` prints and `ale_health.py` flags when it does not.
