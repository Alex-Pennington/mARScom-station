# Progress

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
