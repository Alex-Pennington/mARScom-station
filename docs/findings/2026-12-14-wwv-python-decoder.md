# Why the Python WWV decoder is here

**Needed by `tools/station_char.py record LABEL rx --ssh`.** It checks an RTL-SDR receiver and the station clock. The production scanner uses a separate decoder. This audit covers `36fee008`.

## Origin

Merge `af79ae65` of `feat/wwv-time-decode` quotes Alex on 2026-12-05 as saying “ok we need to have this decode the time on wwv also as a test” and “yes on the pi”. He asked for the test. The implementation chose Python. No numbered issue or separate brief was found. `ROADMAP.md:84-90` asks to “wire it into the whole appliance” for the scanner clock.

All four commits name Claude session `session_01CV2JSw6xD87oTaeEDVETvW`.

- `3a62601e` “station_char rx: WWV time code decoded on the station (wip, tests follow)” added the decoder and caller.
- `88db62a5` “tests: wwv_timecode on synthetic WWV audio”
- `f8e14f56` “tests: record rx's WWV time code over faked ssh, scp, rtl_fm and date”
- `bc44359d` “station_char rx: time the WWV capture from rtl_fm's first output bytes” refined timing and cited NIST SP 250-67 (`tools/wwv_timecode.py:10-19`).

## Where it runs

The only operational caller is the receiver check. It chooses the strongest WWV band heard, copies the standard-library decoder to station scratch and runs it on recorded AM audio. Only the decode JSON comes back from that step. The check compares station UTC with WWV and records the offset, uncertainty and verdict (`tools/station_char.py:1248-1314,1382-1402,1659-1698`, `templates/station-characterization/checklist.json:47-48`). The tester scanner pauses for it (`deploy/tester-scan/README.md:169-172`). Two attempts fell below the contrast threshold and scored “not run” (`38fff5af`, `PROGRESS.md:3750`).

Both programs decode WWV time. The station build compiles phoenix-wwv's `wwv_live` at default pin `bfcf6fa` (`scripts/station_build_voror.sh:51,247-263`). The scanner feeds it I/Q for a sample clock fix (`scripts/ale_scan_gangleri.sh:105,395`, `src/ale_scan.cpp:155-157`, `docs/wwv-clock.md:8-18,22-34`). No production script, service unit or build step invokes the Python decoder. Choice 6 uses `wwv_hold.py` to suspend scanner blocks (`scripts/test-menu.sh:361-372`, `docs/wwv-clock.md:57-62`).

## Gate coverage

- `unit:scan-clock` runs `tests/test_wwv_timecode.py:21,103-206,265-275` on synthetic audio through the module and CLI. `unit:radio` runs `tests/test_station_char.py:31,1673-1674,1818-1824` through simulated station commands (`66bb1714`, `tools/harness_targets.json:279,283`).
- A decoder edit selects `unit:scan-clock`, four T0 checks and `t1:wwv-clock` (`tools/harness.py:158-174`, `tools/harness_targets.json:247-249,257,302`). T0 and T1 do not run the decoder. T1 uses a stand-in that prints a clock fix (`tests/wwv_clock_leg.py:3-11`). The unit row in `docs/wwv-clock.md:75-80` covers Python decoding. It does not test the pinned binary.
