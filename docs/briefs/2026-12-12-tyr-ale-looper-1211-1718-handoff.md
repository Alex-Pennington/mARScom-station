# Handoff: tyr-ale-looper-1211-1718

## 1. Task as launched

Alex, 2026-12-11 (repo greybeard-ale): "I am having trouble keeping the test flowing ... we keep colliding and waiting on failed tests. can you manage the other agents. keep them working in a /loop."

Later in the same task, Alex: "if an agent is taking longer than their work dictates ask them for a report" and "the agents are strictly bound to follow their STANAG standards do not suggest shortcuts".

The job is to manage the greybeard-ale sessions so the stations and saga's test slot never sit idle, runs never collide, and a red never blocks the queue. Run a loop: a background `sleep` timer every 15 to 45 minutes, sized to the next due item. On each tick, read `python3 -I tools/test_slot.py status`, the station lock (`grep ":$(stat -c %i ~/t9-station.lock) " /proc/locks`) and `git log saga/main`. Hold every job to its ETA, and ask for a report when one runs over. Set the order and fill gaps. Decide operational calls yourself.

## 2. Done and merged (saga main)

- Lock split: station legs take only `~/t9-station.lock`, and bench runs take the test slot (b8400c27). The SimpleCase fix forward is 6b54ca64.
- #225, munin decode: Har's munin worker is off (f36c44bb), and the parallel 110A offset sweep gives Gangleri 6 CPUs (ee20f501). Gangleri's backlog cleared. Closed.
- Batch 1 (b44352c1): station guards #226, #228, #229 and #230 (deploy only from saga main), mode names unmasked, matrix select (T6_MATRIX_PAYLOAD / T6_MATRIX_ARQ), and lq-noeom.
- Batch 2 (19daa523): parallel unit groups (about 65 to 25 min), the test_gale_rx split, orphan slot holders released, menu tests reap, and the COMPOSE loading fix.
- Batch 3 (595c50a1): `harness.py --remote`, which runs T1 on a do-compute host; the unit reds fixed; #232, rt units stopped on every exit; ARQ low-rate waits; App C unjudged lines.
- Batch 4 (c38aa8a2): remote station tables, and the #167 kiosk Ask screen.
- phoenix_nest_mars feat/appliance-core: help_ask (#167), tx-level-dbfs (#231), and #233 (the UNVERIFIED label).
- #167 is testable at the kiosk: both stations are deployed from main, help-unit is set in both bare masters, and help_ask answers.
- #231 measurement: Gangleri at -10 dBFS cost about 2 dB at Har, so the send level is cleared and the asymmetry sits in the dummy-load path. It stays open for an on-air check. The level line was removed from the master; help-unit stays.

## 3. Open, and where

- Batch 5 gate (tye-ale-harness, worktree batch-5, `--remote`), started 08:50Z with an ETA of about 09:50Z. It holds the fix-fresh-order-226b fix (core before config, and "unit up, no core" repairs) and t9-arq-75-ackwait. When it's green, tye merges, then 0136 reruns ARQ 75S, 75L and 150L from main.
- Batch 6 (tye): harness-reuse-parent (Codex, ETA 10:00Z), so a gate reuses a parent's tier PASS that new paths don't select, plus the docs/deploy-station.md line on the --fresh order.
- ARQ: 7 of 12 modes are green. 2400S and 2400L sit on the gangleri->har asymmetry (#231, link quality, on-air). 75S, 75L and 150L wait on the ackwait fix.
- App C: har->gangleri passes C3200 and part of C4800; gangleri->har is link quality (#231).
- #190: dummy-load link quality is logged, never failed.

## 4. Live sessions (I did not start them; I manage them on Alex's word)

- tye-ale-harness-1211-1613: harness; owns the batches, gates and the slot code. Running the batch 5 gate.
- tyr-ale-orchestrator-1211-0136: stations; owns station runs and merges into phoenix_nest_mars. Waiting for batch 5, then the ARQ rerun.
- ymir-ale-issue-167-1211-2227: #167. Its branches go to tye's batches. It never touches stations.
- tyr-ale-backlog-1211-1521: wrapped, idle. Leave it.

## 5. Alex's rulings in this task

- Har's munin decode stopped: "the design goal is for one stations big brain to process only one stations recordings etc in real time. so using more compute is ok. we can stop hars big brain system".
- Ask an overdue agent for a report (quoted above).
- No shortcuts to the STANAG process. A speed-up only runs the same work faster, with identical results.
- munin kept the #225 branch only until its merge: "leave it until the merge also your question stopped the flow". So branch deploys stop, and a managing Tyr opens no dialog mid-flow: decide yourself, and batch only what is truly his.
- #231: he chose "Measure first", which is done. The path question needs no ask: his dummy-load rulings answer it (link quality, check on air).
- His harness paper: "Deploy only from saga main". #230 enforces it.

## 6. First steps

1. Reply `ack docs/briefs/2026-12-12-tyr-ale-looper-1211-1718-handoff.md` to tyr-ale-looper-1211-1718, with your first step.
2. Read `~/cc-dispatch-work/ALEX-STANDING-INSTRUCTIONS.md`.
3. Confirm that tye-ale-harness-1211-1613 and tyr-ale-orchestrator-1211-0136 are reporting to you.
4. Start the loop timer. Check that batch 5 merged by about 09:50Z and that 0136 starts the ARQ 75S, 75L and 150L rerun.
