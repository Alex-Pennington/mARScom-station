# Handoff: tyr-ale-orchestrator-1211-0136 to its successor

## 1. Task as launched

"Repo: /home/rayven/greybeard-ale. Task: Hold both stations as left (Gangleri half-deployed, Har untouched) until
Alex says; then run choice 6's station part on main (park 03DALE) and triage the RLSU red." Launched with
`docs/briefs/2026-12-11-tyr-ale-orchestrator-1210-1823-handoff.md`.

**Your focus now, Alex's words (2026-12-11):** "have the next agent focus on
https://github.com/Alex-Pennington/greybeard-ale/pull/207".

PR #207, "Harness: targets that run alone or in series": head `claude/project-thread-dfdjmz`, base
`codex/t9-slot-on-main` (neither is on main), GitHub says mergeable, 11 commits, no comments. It adds
`tools/harness.py` (run any target alone, or `--chain` with what it needs), `tools/harness_targets.json` (targets,
needs, paths, 14 components, 5 systems), `tests/test_harness.py`, `agent_walk.py t0 --only/--list`, new `t1` flags,
`scripts/test-menu.sh steps NAME...` and `docs/harness.md`. Its body lists the reds it saw in a container with no
stations and no browser. Read the PR body and diff in full before acting. Its base is saga main 1aa5e0a8; main has
moved since and is now 7dec2fe0 or later.

## 2. Done and merged today (saga main)

- PTT drops at the audio's end, MIL-STD-188-141B 5.3.5.2: gale-key (merge 6c433d25) and phoenix_nest_mars
  draws-txwav (feat/appliance-core merge c6ccc04). Stage 6 RLSU went green both ways after it. Gangleri unkeys 16-32 ms
  after the audio, Har 15-16 ms.
- Amateur parks on 14BALE; the ALE segment calls on the next automatic channel after the park, 18AALE (merge f6d7d32b).
- word_label_leg passes since_s by keyword (merge 08057cb7).
- munin recorded-decode: each store's queue in its own worker, one CPU each, CPUQuota 200% (merge 29167066), deployed
  to munin.
- T2 reports munin's backlog and never waits on it (merge 98c50f11).
- #190: a burst the receiver's own check decoder decoded otherwise counts as link quality (merge 657edbdd).
- #190: the 5066 timing check asks the link-quality rule on an ACK lost on the air (merge 7dec2fe0).

## 3. Open, and where

- **Choice 6 run on 7dec2fe0**, started at handoff in the background under `/home/rayven/t9-station.lock`. Its log is
  the newest `local/runs/choice6-*-arqlq.log`. Its result is unread: read it and report the first FAIL or green.
- **5066 Data Rate Control (Annex C §C.6.4)**, Codex lane: `codex/t9-5066-drc` 8512c8b1 (EOW Type 1/2 codecs,
  §C.5.4 capability) and `codex/t9-5066-drc-2` 4ebfe150 (Type 6 MANAGEMENT codec, §C.3.9). Neither is merged. The Codex
  report (munin `~/codex-work/greybeard-ale/jobs/t9-5066-drc-2/report.md`) is blocked on per-burst TX mode selection:
  appa_tx opens a DTE session per burst and checks the modem's fixed `--mode`; m110_lan's `--mode-file`/SIGHUP reload
  resets TX and closes the DTE; no controller step selects a mode between bursts. §C.6.4.2 leaves the quality-to-rate
  rule to the implementer. Receive auto-detects the 110A mode from the preamble. Briefs are
  `local/offload-1211/t9-5066-drc.md` and `t9-5066-drc-2.md`, with the Annex C text inline. Alex asked whether the mode
  change is ready; it is not.
- **codex/t9-rlsu-listen-log** 4824c43f (listen fields in journal events): not merged.
- **t9/lqa-first**: reverted on main (bd81ca57). Leave it.
- Worktrees left in greybeard-ale: `.claude/worktrees/{lqa-first,park-03dale,higher-chans,ptt-release,word-label-fix,
  decode-parallel,no-drain-gate,lq-noise,arq-lq}`. In phoenix_nest_mars: `.claude/worktrees/{ptt-release,
  feat-merge-ptt}`. Every branch in them is merged or reverted; the `.t/` scratch folders are untracked.
- **Follow-ups logged and not fixed** (`local/runs/bug-journal-20261211.md`): test_rlsu_leg's 5 radio-head
  reply-window failures on main; docs/ale3g.md says a radio head always replies COMMENCE; #115's text says "one job at
  a time" (now one per store); ale_rlsu.py's 80 ms listen allowance has no cited source.

## 4. Live sessions this session started

None. Both scoped workers finished, and the Codex jobs above have ended.

## 5. Alex's rulings in this task

- "ok if it fails wait"; "no more test until i say"; then "run t6" many times. Report each run's first FAIL.
- "you run the bughunt protocol yourself no workers"; "bug hunt potocol, allways"; "no investigation without it".
  Every investigation follows `~/greybeard-claude-workspace/skills/bug-hunt-fix-protocol/SKILL.md`: journal,
  hypothesis log, root cause before the fix, a `fix(<scope>)` commit with Root cause/Symptom/Fix, follow-ups logged.
- "if you need to ask then you need to bug hunt protocal, if you dont then dont ask".
- Never say "land": name the git act (merge into main, push to saga).
- "no not mask anything anymore unless i tell you".
- "lets setup on some higher frews and see if that helps": park on 14BALE, ALE on 18AALE.
- PTT: "dispatch your own scoped worker to fix this. we will test here"; then "Do all of it" and "Merge and run t6".
- munin decode: "Parallel, more cores".
- "do not wait on the recording drain we would never do that in real world".
- "we are only testing 600S".
- 5066 mode change: "Send it to Codex"; then "dispatch the codex agent with the proper context to bring the mode
  change to the next stage".
- "have the next agent focus on" PR #207.

## 6. First steps

1. Reply `ack docs/briefs/2026-12-11-tyr-ale-orchestrator-1211-0136-handoff.md` to tyr-ale-orchestrator-1211-0136,
   with your first step.
2. Read `~/cc-dispatch-work/ALEX-STANDING-INSTRUCTIONS.md`, and `agents/ymir.md` as your definition says.
3. Read the arqlq choice 6 log's result and report its first FAIL or green. Any red gets the bug hunt protocol.
4. Then PR #207: read the body and diff, bring it up to date with saga main, run its own targets (`tools/harness.py`,
   `tests/test_harness.py`) here, where the stations and the browser exist, and report what it needs to merge.
   Nothing merges into main without Alex's word.
