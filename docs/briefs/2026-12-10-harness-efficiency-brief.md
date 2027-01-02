# Brief: choice 6 harness efficiency review (harness slot, 2026-12-10)

Ordered by Alex, 2026-12-10, in the session tyr-ale-orchestrator (successor of 1210-1713): one Opus worker reviews the
choice 6 harness against the findings below and changes it, folded into the harness slot so it does not collide
with the two harness workers already running. His findings, as he gave them:

1. Today's choice 6 went red at about 19:44Z on a harness fault (#202, gale-rx start limit): 80 minutes with no
   product verdict.
2. About 33 minutes of each run waits on the opening WWV block (#203 item 7).
3. Choice 6 does not run T0 and T1 first.
4. False greens: T3 can pass on an old result, the LQA poll can leave settings changed, and the LQA steps can go green
   without polling.
5. One harness fault throws away the whole run. Split choice 6 so each leg's verdict stands on its own.
6. Each session works out the station preflight again. One command should give the T2 read of both stations.
7. Each verdict takes about 2.5 hours. Aim for several a day.

## Who has what

- Findings 1 and 2: branch `t9/cleanup-wwv` (worker A): #202 (gale-rx start limit), the test-made scanner restart
  skips its opening WWV block (Alex chose "Skip it", ROADMAP.md "Landing order"), #203 item 7.
- Findings 3 and 4: branch `t9/harness-203` (worker B): #203 items 1, 2, 3, 5, 6, 8, 10.
- **This worker: findings 5, 6 and 7, and the before/after measurement.** Review all seven; where a fix for 1-4 is
  in A's or B's branch, do not redo it; report a gap in it to Tyr instead.

## Order (no collision)

1. Now, read only: review the harness (`scripts/test-menu.sh` choice 6, `tools/*_leg.py`, `tools/fresh_station.py`,
   `tools/agent_walk.py`, `tools/test_service.py`, `tools/wwv_hold.py`) against the seven findings. Measure the
   baseline from today's run (`local/test-menu/20261210T182457Z-6.log`, menu log
   `local/choice6-20261210T182457Z.log`, and the 2026-12-09 green `local/test-menu/20261209T220620Z-6.log`): wall
   time per leg, and minutes spent waiting (on WWV, scanner ready, busy checks, restarts, settle loops) as against
   testing. Send Tyr the baseline table and the change plan.
2. Edit only after Tyr messages that A's and B's branches are on main. Then merge saga/main into your branch and
   build on it.

## The changes (findings 5-7)

- **5, legs stand alone.** One leg's harness fault must not void the others' verdicts: each leg reports its own
  verdict (pass, product fail, harness fault, link quality #190), the run goes on past a harness fault where the
  stations are in a known state, and the summary keeps them apart. The station restore on every exit path stays.
  ROADMAP gate: a harness bug has its step marked known broken and logged, and the run goes on. Choice 6 stays one
  command (Alex, 2026-11-30).
- **6, one preflight command.** One command gives the T2 read of both stations (checkout and hand edits, services,
  leftover test service by the `test_service` probe, WWV switches, station lock) with an exit code, and choice 6
  uses the same code. No second copy of any check.
- **7, throughput.** Cut wall time toward several verdicts a day. Every wait that is not what the step tests is a
  defect (ROADMAP rule 5, 60 s cap). Candidates: offline prep before taking the lock; overlapping per-station work
  that keys nothing. Never key both stations at once; idle checks stay. A change that alters what is tested (dropping
  a repeat check, parallel --fresh deploys, LQA opt-in in setup) needs Alex's ruling: list it for Tyr, do not make it.

## Rules

- Worktree `.claude/worktrees/harness-eff-t9`, branch `t9/harness-eff`. Commit there, push the branch to `saga`,
  never merge to main, never force-push, stage by explicit path.
- Never touch a station: no ssh to gangleri or har, no `/home/rayven/t9-station.lock`, no live leg, no choice 6.
  Tyr runs the live choice 6. Scratch under the worktree (`.t/`), never `/tmp`; set `TMPDIR` there.
- Each fix comes with a test that fails on the old code. Each lands on T0 and T1 (`tools/agent_walk.py t0`, `t1`).
  Run only the tests for files you touch, plus T0 and T1.
- Record the wall time and the minutes spent waiting, before (step 1) and after (Tyr's next choice 6), in PROGRESS.md
  through Tyr: send Tyr the table; Tyr records it.
- Escalate to Tyr (SendMessage to "main"), never to Alex. Never tell Alex a step is his.

## Report

Branch tip, diffstat, each finding's change at file:line, the tests that fail on old code, T0/T1 exits and log paths,
the baseline table, and the list of changes that need Alex's ruling. Then `/wrap`.
