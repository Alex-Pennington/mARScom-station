# Handoff: tyr-ale-fable-1214-0927 to its successor

Read `~/cc-dispatch-work/ALEX-STANDING-INSTRUCTIONS.md` in full before acting. It binds you.

## 1. Task as launched

Alex's launch prompt, spelling corrected: "Repo: /home/rayven/greybeard-ale. Task: Do an independent
analysis of the 110D modem core, look at the struggles we are having over the last few days. Note Codex
set up a DSR droplet on do_compute; if you need to have Codex run some test let me know. Also you can
dispatch Sonnet workers to run your own do_compute testing if needed... you should act as a supervisory
agent and preserve your context by handing off tasks to workers."

That analysis is finished. Your task is what Alex chose on 2026-12-14 in the dialog, "Handoff and wrap":
drive the fixes for #243 and #244.

## 2. Done

Nothing is merged into `main`. No code is changed.

- The analysis report and its evidence are committed on branch `analysis/110d-core-1214`, pushed to saga:
  `docs/analysis/110d-core-2026-12-14/REPORT.md`, one folder per worker beside it, and
  `bug-journal-20261214.md` (the hypothesis log). The branch is not merged; merging it needs Alex's word.
- Six issues filed on Alex's word ("File all six"): #243 Poor-channel failure of Table D-LXIV for WID 2-9
  and 13; #244 D.6.5 Doppler sweep failure; #245 equaliser loss on a band-limited channel; #246 no 110D
  quality figures logged at the stations; #247 no impaired-channel merge gate for the QAM waveforms;
  #248 the Gangleri-Har radio path.
- The full result sets, scripts and the library inventory are on saga, untracked, under
  `~/greybeard-ale/local/analysis-110d-20261214/`. No audio is kept there.
- Every do_compute host this session started is destroyed.

## 3. Open, and where

- **#243** (your task). Located cause: the data-phase frequency loop gains in `track_probes`,
  `third_party/m110-modem/src/m110d/appd_rx.h:1313-1315`; secondary, the two-low-fit end rule at
  `:1690-1703` and `appd_stream.h:270-282`. The reviewer's test variants are evidence, not a fix:
  `docs/analysis/110d-core-2026-12-14/review2/results/diffs/`. They ran one hour per cell, on four
  waveforms, never on AWGN. The done-statement in the issue asks for the standard's measurement time.
- **#244** (your task). Located cause: carrier offset estimated once at preamble lock, `appd_rx.h:666`,
  `:555-567`, with the data loop starting at zero drift, `:1274`. No variant tried passes it; the fast
  loop everywhere breaks WID 10 on the Poor channel. The two issues touch the same loop: a change for one
  must be re-run against the other.
- **#245**. Blocked on Alex: an equaliser design needs his approval before it is built. Do not start it.
- **#246, #247**. Not assigned to you. Branch `saga/codex/live-110d-modem-log` bears on #246.
- **#248**. Station hardware, not a repo job. Not assigned to you.
- No branch and no worktree exists yet for #243 or #244.

## 4. Live sessions this session started

None. Every worker was an in-session agent and has finished. `ListAgents` shows no session started by
this one.

## 5. Alex's rulings in this task

- "ok, note don't use SAGA or MUNIN for compute hosts / use a do_compute". Every build, sweep, simulation
  and measurement runs on do_compute.
- Constellation view and per-burst signal metrics: dialog answer "Recommend only". It is in the report as
  a recommendation. Build nothing and file no issue for it.
- "the impairment testing is what the sindri agent was working on. it should have all been merged at this
  point, however if the testing was lost or incomplete do it again. we have STANAG standards we need to
  meet". The audit found the sindri research unmerged and limited to WID 0 (report section 6).
- "ok focus on finishing your work, your task to interact with the other agents was a one time thing ...
  do that and then cease communications with them". This session sent the looper two messages on his
  word and no others. That permission does not pass to you.
- Findings: dialog answer "File all six (Recommended)".
- "after you commit your result and inform the looper /wrap".
- Fixes: dialog answer "Handoff and wrap (Recommended)": a successor takes the fixes for #243 and #244.
- Not ruled in this task: whether the fix work goes to the Codex lane or to workers. The launch prompt's
  leave to dispatch Sonnet workers was given for the analysis testing. Read the memory notes on the Codex
  lane and on Claude agents, look for a Codex branch on each issue before dispatching, and ask Alex if
  the route is unclear.

## 6. First steps

1. Reply `ack docs/briefs/2026-12-14-tyr-ale-fable-1214-0927-handoff.md` to `tyr-ale-fable-1214-0927`
   with your first step.
2. Read the standing file, then `docs/analysis/110d-core-2026-12-14/REPORT.md` on branch
   `analysis/110d-core-1214` and issues #243 and #244.
3. There are no live sessions to confirm.
4. Fetch saga and GitHub. Check whether Codex has opened a branch for #243 or #244 before any dispatch.
5. Follow the bug-hunt-fix-protocol skill: the journal and root causes are in the report folder; the fix
   is minimal, on its own branch and worktree, with a `fix(m110d)` commit.
6. Prove each fix on do_compute against the issue's done-statement: Table D-LXIV Poor and AWGN columns,
   D.6.4 and D.6.5, through `m110d_chan`. Merging into `main` needs Alex's explicit word.
