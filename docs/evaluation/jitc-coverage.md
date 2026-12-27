# JITC ALE coverage for MIL-STD-188-141B

This inventory covers the procedures identified in this checkout. The full JITC
Appendix C is absent. **GAP** means there is no verified mapping. The four
unnumbered cases need their subtest numbers checked against the original.

| Subtest / step or case | Observation | Harness evidence |
|---|---|---|
| 35 / 5 | Protocols, individual call, both operators see `up` (A.5.5.3.4) | T1 `tools/agent_walk.py::run_ale_case`, station `tools/ale_leg.py::after_grant`, stub `apps/gale-web/src/screens/main/link.test.tsx` |
| 35 / 6 | Manual release, both operators see `ended` (A.5.5.3.5) | T1 `tools/agent_walk.py::run_ale_case`, station `tools/ale_leg.py::after_grant`, stub `apps/gale-web/src/screens/main/link.test.tsx` |
| Scan | Ten channels at both 2 and 5 channels per second | Partial (offline) — `tests/test_ale_scan_source.py::Source.test_jitc_ten_channel_scan`, `tests/control_socket_test.cpp::cue`, `tests/test_gale_rx.py::ScanCue.test_jitc_scan_release`; station test `tools/jitc_scan.py`, `tools/jitc_call.py` (engineering choice e19), not yet run |
| Group call | Each response in its assigned slot | Tested at T0 `tests/ale_link_test.cpp::test_star_group` |
| AllCall | Reception without a keyed response | Tested at T0 `tests/ale_link_test.cpp::test_allcall` |
| AnyCall | Slotted responses | Tested at T0 `tests/ale_link_test.cpp::test_anycall` |

[The link analysis](../ale-link.md) relates Table B-1 references 135 and 136 to
Table C-35.1. Steps 5 and 6 provide the observation points. The result column
does not specify an alert, and the table lists 135 under step 16. These are
partial checks of Subtest 35. Both harness paths use `main_link_check` to
compare MAIN with the core. The stub checks display behavior only.

## Scan (unnumbered)

The [scan plan](../live-receive-plan.md) cites the JITC ten-channel runs.
The JITC 141B conformance procedure has a scan test (table C-28.1): steps 4 to
11 scan and stop, and steps 17 and 18 time the scan of two channels at 2
channels/s and five at 5 channels/s. It gives no tolerance. The ten channels
are in its link establishment test (A.4.2.3, at most 14 s to link). The
observations below use Appendix A.

- **Scan at 2 and 5 channels/s** (A.4.2.1, Table A-XV). `test_jitc_ten_channel_scan`
  runs ale-scan on silent IQ with one channel per window. It checks each visit
  in plan order through two cycles, including wraparound. The expected dwell
  and cycle are 500 ms and 5 s at 2 channels/s, 200 ms and 2 s at 5 channels/s.
- **Stop on a call to self** (A.5.5.3.2). `cue` checks the scanner's decoded
  TO word against the first own address word, including padding, and rejects
  another address and a different preamble. `test_jitc_scan_release` starts
  with a matched cue and checks the controller orders a hold on that channel.
- **Resume** (Table A-XV, A.5.5.3.5). `test_jitc_scan_release` checks both
  rates. An unanswered cue expires after Twce (two cycles). An answer keeps
  the hold past Twce until the link claim ends. In `tests/test_gale_rx.py`,
  `ScanCue.test_a_call_heard_moves_the_transceiver_answers_and_resumes` and
  `ScanCue.test_no_call_to_this_station_ends_after_twce` check release at the
  scanner stub and return to the schedule.

Replay measures sample time. Engineering choice e19
([the procedure](../test-procedure.md)) measures on a station the dwell and the
scan time on the real receiver, retune included, and, with `--with-call har`,
the stop on a call and the scan after the link ends. It has not run. It does
not measure signal acquisition within the dwell or the linking probability.
The CAT audio plan refuses 5 channels/s because 200 ms cannot hold a full word.

## Collective call procedures

The [stage 4 roadmap](../../ROADMAP.md) lists the three call procedures.
The three call rows cover the observations available here. The missing
Appendix C prevents checking step numbers or claiming additional steps.
No radio, operator display, or hardware slot latency was measured.

Run `build/ale_link_test --collective` after building the `ale_link_test`
target. The following checks use Appendix A of MIL-STD-188-141B.

- Group call checks the scan rotation and repeated leading list, reverse
  slots at 14, 31 and 48 Tw, and the subset ACK at 62 Tw
  (A.5.5.4.3.1–7). The initiating call waits through busy and Twt (A.5.4.7.1).
- AllCall checks global and selective reception, TIS, TWAS and silent
  Twa expiry (A.5.2.4.7 and A.5.5.4.4).
- AnyCall checks both suffix lengths, the response address budget,
  16 random slots of 20 or 23 Tw, collision selection and a multiple-member
  ACK (A.5.2.4.8 and A.5.5.4.5). Collision candidates are injected at
  decoded-word level. Equal-power overlapping audio capture remains untested.

`tests/ale_link_test.cpp::test_collective_audio` exercises the three
procedures through the modem. `tests/test_ale_link.py::TxDirTest.test_collective_commands`
checks the operator socket and WAV orders. Use `LINK` with comma-separated
individual addresses or selectors, optional `SCAN` in milliseconds, and
optional `TWAS` to return to scan. The station's individual-answer grant
does not authorize a slotted reply.

Run `python3 -I tests/test_jitc_coverage.py` at T0 after changing a citation or mapping.
