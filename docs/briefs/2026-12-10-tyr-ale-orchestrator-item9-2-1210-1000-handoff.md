# Handoff: tyr-ale-orchestrator-item9-2-1210-1000 to its successor (2026-12-10)

## 1. Task as launched

"Repo: /home/rayven/greybeard-ale. Brief: read /home/rayven/cc-dispatch-work/sandbox/brief-tyr-ale-item9-cont-1210.md before you act."
That brief: greybeard-ale ROADMAP.md "Landing order (Alex, 2026-12-07)" item 9, continued. Read it; it still holds the standing for this work (dont stop, one choice 6 per landing, Codex rejoined and audits claims, MELPe only inside choice 6, stage 8 waits on #167, Mercury held, on-air MARS waits for the allocation, #111 live waits for the radio reconfigure, #129 primitive only).

## 2. Done and merged (saga main; land from the detached worktree .claude/worktrees/land-t9, merge --no-ff, push HEAD:main, then ff the main checkout)

- t9/menu-t0-fix (merge af85167a): choice 6 unit expectations follow the LQA polling step; T0 runs tests/test_test_menu.py.
- t9/wwvoff-snap (d5c5b9d3): clean-removal check ignores wwv-off and wwv-defer-once, waits out a WWV block.
- codex/t9-190-both-ways (4d0b3d1e, #190): MELPe 2400 known link fail both directions.
- t9/lqa-svc-call (3c1d9000): gale_rx polls gale-key's grants every 2 s.
- t9/eng-make-station (7f837151): engineering kiosk e15 --cross no longer crashes.
- t9/link-quality (ade955bb, #190): tools/link_quality.py; a link-quality miss is logged "LINK QUALITY (to test on air, #190)" and does not fail choice 6; every other failure still fails.
- PROGRESS.md entry for this session (1ec401c2).

## 3. Open, and where

- UPDATE (later 2026-12-10): t9/munin-decode is at 67509bd9 on saga, NOT merged. Cause: two zero-byte recordings (closed at 15:23Z when the recorders restarted) made gale-recorded-decode.service on munin fail every pass. The fix skips an empty recording and writes its captures/<stem>.modems.json listing so T2's "recorded" check does not count it stuck; tests/test_recorded_decode_empty.py fails on the old code. Munin runs only the earlier cf15545d copy of tools/recorded_decode.py (skip, no listing). Land 67509bd9, copy tools/recorded_decode.py to munin ~/recorded-decode/code/tools/, confirm the next pass exits 0, then run choice 6.
- Choice 6 has not gone green on main today. Last run (ade955bb, log local/test-menu/20261210T162422Z-6.log) stopped at Gangleri's --fresh T2 check "munin-decode": munin's user unit gale-recorded-decode.service fails 14 of 19 runs since 10:37 EST, "Recording decoder failed (OSError)" on two recordings. Worker on branch t9/munin-decode, worktree .claude/worktrees/munin-decode-t9, diagnosing and fixing (records read only). When it reports: re-audit, land, run choice 6 (`flock -w 28800 /home/rayven/t9-station.lock scripts/test-menu.sh 6 > local/<name>.log 2>&1` from ~/greybeard-ale, in the background). When green: close #116, #147, #188; comment #111 (code landed, live leg waits for the radio reconfigure; stays open). Check the run's "== link quality, to test on air (#190)" section: the link-quality rule has not yet run live.
- #125 Ground Zero live leg: branch t9/gz-125-live5 (c06e62d5, on saga), worktree .claude/worktrees/gz-125-live5-t9. Holds the AMARS park retune (tools/gale_rx.py named_park, passed live) and the core channel-plan fix (tools/test_service.py channel_put/remove, not yet tested live). Needs one live Ground Zero pass on both stations (runner local/live/run.sh in that worktree, git-ignored, under the station lock), then landing and choice 6. Dispatch a fresh worker from that branch; merge saga main first.
- #125 runner gap: local/live/run.sh's restore restarts only gale-rx; local/live/gz-20261210T144050Z.log shows gale-key inactive on Har after a run. Check gale-key on both stations before any live step; fix the runner's restore.
- #190: open until the on-air test. Gangleri's SDR shows no change (noise ref -127.2 dBFS/Hz, Har's sweep >= 45.6 dB over it) but Gangleri's FT-897D live 110A margin fell from about 20 dB to 9-12 dB; Har's SDR sees a carrier +99 Hz at -9.5 dBc when Gangleri keys (12-05: +12.8 Hz, -36.6 dBc). Unexplained.
- tests/test_station_char.py: one failure, test_eng_direct_table_is_read_not_copied (e6 menu table order). Unfiled.
- Brief carry-overs still open: frontend_set lazy-imports the engineering modules into station deploy maps (undo before the stage 8 image); no Maximum Tune Time column in the services tables; Har's wwv_live placed by hand.
- Item 9 is not marked done in ROADMAP.md. When #125 lands with a green choice 6, append the done note to item 9's line (never a new line) naming what is held: Mercury, on-air MARS, #167, #111 live, #129 beyond the primitive.
- Old t9-* worktrees from earlier Tyrs remain; gz-125-live3-t9 holds an abandoned half-merge (leave it). `git worktree prune` is blocked by the guard over a dead record (melpe-optional/.t/nomelpe at 74165a2b).
- Worker constraints file: ~/cc-dispatch-work/sandbox/tyr-ale-item9-t9/worker-common.md.

## 4. Live sessions this session started

None. Every worker this session started has finished (ListAgents shows them completed). An earlier in-process successor Tyr was stopped on Alex's order; it merged and pushed nothing.

## 5. Alex's rulings in this task (settled; never ask again)

- 2026-12-10, on #190: "log the 2400bps as a link quality fail and move forward, note it for later testing" (from the earlier Tyr; applied to both directions).
- "note your /offload now contains the ability to use a codex agent with a good model for offloading work to a cheaper subscription": jobs that need no station go to /offload lane 4 (Codex on munin).
- "stop if the signal path has degraded" (it had; on-air testing was stopped).
- "use the engineering tools to test the signal quality" (done: e3, e15 --cross both ways).
- "file the failure as link quality to be tested but not failed until tested on air." (built: t9/link-quality; on-air testing resumes under this rule).
- "why are we waiting" / "are you still offloading work": move faster; offload repo-only jobs to Codex.
- "you started the succesor i your own session stop it", then "antipattern": a successor is never an in-process Agent subagent. Never start a Tyr or any coordinator inside your own session.
- "stop all work" (all work stopped; this handoff restarts it in a separate background session on Alex's /handoff).
- Alex's /handoff line, his words: "any job that doesn't need a station goes to the Codex lane. That covers code changes, tests and docs. Jobs that need the stations stay with Claude workers. I'll also test whether Codex jobs on Munin can reach Gangleri and Har over ssh, so the line between the two is based on what the lane can actually do." Codex lane: `ssh munin.internal ~/.local/bin/codex-job <repo> <base> <slug> [model] < brief` (see the /offload skill, lane 4); re-audit its codex/<slug> branch before merging.

## 6. First steps

1. Reply `ack docs/briefs/2026-12-10-tyr-ale-orchestrator-item9-2-1210-1000-handoff.md` to tyr-ale-orchestrator-item9-2-1210-1000 with your first step.
2. Read ~/cc-dispatch-work/ALEX-STANDING-INSTRUCTIONS.md, then the launch brief in section 1, then ROADMAP.md "Landing order" item 9.
3. Test whether a Codex job on munin can reach Gangleri and Har over ssh (a read-only probe job), and record the result in the #190 or item-9 handoff notes, so station work routes by what the lane can do.
4. Land t9/munin-decode (67509bd9), deploy tools/recorded_decode.py to munin, confirm its next pass exits 0, run choice 6 on main; when green close #116/#147/#188 and comment #111.
5. #125: fix local/live/run.sh's restore (gale-key), then one live Ground Zero pass from t9/gz-125-live5 with a Claude worker (it needs the stations).
