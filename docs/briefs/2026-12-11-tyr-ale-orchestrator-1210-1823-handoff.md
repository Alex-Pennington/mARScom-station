# Handoff: tyr-ale-orchestrator-1210-1823 to its successor

Read `~/cc-dispatch-work/ALEX-STANDING-INSTRUCTIONS.md` first. Read the memory index
`~/.claude/projects/-home-rayven-greybeard-ale/memory/MEMORY.md`: it holds Alex's rulings, and
several from this session (no Claude agents, Codex lane, fast gate) bind you.

## 1. Task as launched

greybeard-ale ROADMAP "Landing order" item 9: check each line against a record and mark the item
done on what is proven; read the stations' state and run the day's one full choice 6; then the next
work the landing order allows. Ground Zero (#125) deferred. Launched with
`docs/briefs/2026-12-10-tyr-ale-orchestrator-1210-1713-handoff.md`.

## 2. Done and merged (saga main)

- Item 9 marked done: a0e62f89 (ROADMAP + PROGRESS).
- Burn-down and harness landing 81c598ac (t9/land-1210c): #202, #203 (items 1,2,3,5,6,8,10),
  #171 (CONTINUE/NO_TRAF_CHAN), #174, #191, #168, #192, #164, the WWV cleanup. Issues closed with
  citations.
- 856a2180 (codex/t9-no-rec-hash): --fresh checks only the station records (core db-dir and earlier
  core-backups); recordings never read or hashed.
- f77e60de (codex/t9-wal-breach): SQLite -wal/-shm/-journal vanishing at the core's stop is not a
  breach.
- 5d09e9e9: `T6_NO_T0_T1=1 scripts/test-menu.sh 6` runs choice 6's station part only.
- dca4e043: amateur park_channel 14BALE -> 03DALE in plans/services/amateur.json and
  tests/fixtures/services/amateur.json. Also changed (untracked, outside the repo) in
  ~/.local/share/greybeard-ale/station-bare-files/{gangleri,har}/services/amateur.json; the old
  copies are in ~/.local/share/greybeard-ale/station-bare-files-backups/pre-park-03dale/.
  gale-rx takes its park from this label (tools/gale_rx.py table_park); park.txt is only a fallback.
- ROADMAP rulings recorded: c795e23d, bed6c54e, f7da9938 (see section 5).

## 3. Open, and where

- **Gangleri is half-deployed.** Alex said "stop" during choice 6 run 20261211T013302Z. Gangleri's
  --fresh had: started the core on a new empty db-dir (old one backed up and verified under
  /srv/greybeard-store/greybeard-ale/gangleri/core-backups/20261211T013302Z-fresh), and moved the
  checkout to dca4e043. The build and unit restarts did not run; gale-rx runs older code. Core and
  gale-rx active. Har untouched. Leave both as they are until Alex says; the next --fresh completes it.
- **Choice 6 on a quiet channel (03DALE) is what Alex wants run.** Last results: run
  20261211T004607Z on f77e60de was green through --fresh, T2, T3, reply windows, stage 5 both; red at
  stage 6 RLSU: Har->Gangleri got CONTINUE, NO_TRAF_CHAN from Gangleri (Gangleri noise -31.7 dBFS,
  busy threshold -27.7 = 4 dB margin). Run only when Alex says; he said "stop" last.
- **RLSU red triage.** Codex job t9-rlsu-busy could not classify it: the responder's listen summary
  is never logged. Codex job `t9-rlsu-listen-log` (base main f77e60de, brief
  local/offload-1210/t9-rlsu-listen-log.md, output .out beside it) was still running on munin at
  handoff: it adds the summary to gale-rx's log and the leg's folder. Not landed.
- **codex/t9-slot-on-main** (9ea5186a, on GitHub origin): harness-eff + test slot + parallel T0 +
  T0/T1 reuse merged onto main by Codex. Not landed. It adds a rule that the db file shrinking at
  the core's stop is a breach: check that it cannot false-alarm (as -wal/-shm did) before it goes
  near a station. Base branches: saga t9/harness-eff 0af72829, origin codex/t9-test-slot 91b9ee0b.
- **#170 (F11 EMCON)**: branch t9/land-170 (4226d34f), worktree .claude/worktrees/land-170-t9.
  T0 and T1 green. Not merged; merge needs a pass over what has landed since.
- #184/#185: need a cited source for follow-on channels (codex/t9-184-185 rejected for invented
  dials). #171 second point (caller's busy level) open.
- Stage 8 on hold until Alex says the appliance is ready.

## 4. Live sessions this session started

None. The Opus harness worker (a23dd113ceb2fe1a0) finished and reported; it could not /wrap.
Codex jobs are not sessions: the one still running is t9-rlsu-listen-log (section 3).

## 5. Alex's rulings in this task

- "Burn them down"; "use the codex offload when possible"; "Harness slot"; WWV opening block:
  "Skip it".
- Store: "Guard the code"; corrected: recordings are not station records; records only (ROADMAP
  c795e23d).
- "you do not have authorization to start a claude agent"; every repo job goes to Codex.
  "Keep the Opus worker" (that one only, now done).
- "the sigterm was an arrant agent disregard it and dont violate scope again".
- One test slot on saga in a fixed order (choice 6, landing gate, worker tests): ROADMAP bed6c54e.
- "do not ask me these types of question this is how this project is geting screwed up" (about when
  to send a Codex job); "all of today and yesterday too"; then "no i didnt say that either" to my
  reading of it, and "take the note out of memory". Do not paraphrase it into a rule.
- "stage 8 is on hold untill i say the appliance is ready" (ROADMAP f7da9938).
- "just run the t6 part not t0 and t1" (T6_NO_T0_T1, 5d09e9e9).
- "no hash check on recordings. dispatch that to codex now"; on gating it: "no", then "Land it as is".
- "the harness is the problem"; tests "were spending as much tokens on the test harness rewrites
  than the appliance"; "the files you touch thing i bet is ballooning this" (run only the one test
  that covers the changed line).
- "park on 03DALE and run the tests"; "Write it directly" (park.txt; not needed, the label sets it);
  "run the test on a quiet channel that is the point".
- Last word: "stop". Nothing is running.

## 6. First steps

1. Reply `ack docs/briefs/2026-12-11-tyr-ale-orchestrator-1210-1823-handoff.md` to
   tyr-ale-orchestrator-1210-1823 with your first step.
2. Read the standing file and the memory index.
3. No live sessions to confirm.
4. Read the result of Codex job t9-rlsu-listen-log when it lands; do not land or run anything on a
   station until Alex says. When he says run: `T6_NO_T0_T1=1 flock -w 28800
   /home/rayven/t9-station.lock scripts/test-menu.sh 6` on main dca4e043 (park 03DALE), watch the
   log for the first FAIL, report in short prose.
