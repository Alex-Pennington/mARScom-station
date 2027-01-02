# Decode routing: the station first, a big brain for the overflow

Every decode of the RSP2 scanner chain runs on Gangleri, the station terminal, and writes to
Gangleri's data store first. munin takes new work only while Gangleri cannot keep up. If
munin or the link is down, nothing is lost and nothing stops: Gangleri keeps everything and
runs behind. munin's results come back to Gangleri's store, and munin keeps no audio. This is
Alex's ruling of 2026-11-25, given through the coordinator.

Labels used below: **measured** means a command was run, **read** means taken from a file, and
**Inference** means reasoned from other figures.

## Load

The scaling rests on matching hardware. munin is an i7-9700 held at 3.0 GHz
(`no_turbo=1`), and Gangleri is an i5-9500 with a 3.0 GHz base clock. Both are Coffee Lake,
so one munin core is one Gangleri core at Gangleri's floor clock. All-core turbo adds about a
third (Inference). Saga, an i5-8600 of the same family, gives the same per-clock figures.

| Decoder | Cores per real-time second at 3.0 GHz | Basis |
|---|---|---|
| ALE, full ±500 Hz search, hard decisions | 0.48 per channel | munin's live engine: 241 CPU-s for 501.7 channel-s over 90 s; 0.466 over 16 h (**measured**) |
| ALE, soft decisions | +8 % | saga: 116.2 s against 107.3 s for 300 s of one channel (**measured**) |
| ALE, exact frequency only | about 0.05 per channel | saga: 11.9 s for 300 s (**measured**) |
| Modems on a closed capture (110A and 110D) | 0.3 to 0.6 per second of capture, one thread | saga on noise: 0.061 and 0.162 at turbo (**measured**); a 110A signal costs 0.38 (`docs/terminal-plan.md`) |

The live scan plan decodes 5.6 channels on average, about 2.7 cores. Its biggest window
costs 3.8 cores. Net plans reach 12 channels in a window, about 5.8 cores.

Gangleri already spends some of its 6 cores:
- ale-scan: 1.07 cores, an upper bound measured at about 1 GHz.
- sdrplay: 0.44 cores, measured the same way.
- WWV: about 0.4 cores during a block (Inference).
- The core and the kiosk: about 0.2 cores (not measured).

That leaves about 3.9 cores free at the floor and 4.6 with turbo. The station therefore
carries the scan plan alone. The 12-channel net plans, and verdict queues during long nets,
are where the overflow engine is used.

## How it runs

```
Gangleri                                             munin
  ale-scan --engine 127.0.0.1:7373 ----------------> (station) ale-engine --tag station
           --overflow-engine 127.0.0.1:7374 --ssh--> ale-engine --tag remote --return-files
           --spool STORE/spool      (visits no engine can take now)
           --results STORE/captures (munin's captures and verdicts, back)
```

**Routing.** Each new visit goes to the station's engine. While the station's backlog stays
high, new visits go to the overflow engine instead, and they come back once it stays low:

| Rule | Option | Default |
|---|---|---|
| Hand off when the backlog stays above | `--route-hand-off` | 30 s |
| ... for this long | `--route-hand-off-sustain` | 60 s |
| Return when the backlog stays below | `--route-return` | 5 s |
| ... for this long | `--route-return-sustain` | 120 s |
| Hand off at once, and spool, when the backlog is above | `--route-hard` | 120 s |

- **What the backlog is.** It is the seconds of audio sent to the station's engine and not
  yet acknowledged. It is measured from the engine's ACKs.
- **Why these values.** A 12-channel window runs at a real-time factor of about 0.6 on the
  free cores, so the backlog grows about 0.4 s every second. The normal alternation between
  windows absorbs a single heavy window. The 5 s and 30 s thresholds with their sustain times
  keep the routing from flapping. 120 s stays below the point where the link's buffers fill.
- **Logging.** Each change writes one line, `ale-scan: route: OVERFLOW to ADDR: station
  backlog 34.2 s > 30 s for 60 s` or `ale-scan: route: RETURN to the station: ...`.
- **A visit is never split by routing.** A visit stays on the engine it started on. The one
  exception is a visit whose engine falls past `--route-hard`: the rest of it is spooled
  from 6 s before that point.

**Spool.** A visit no engine can take now is written to disk as the exact frames it would
have sent (`src/decode_route.h`).
- **Where.** The store comes first. It falls back to `local/fallback/spool` once a write
  there fails.
- **Which jobs.** These go to the spool:
  - a new visit when every engine is past `--route-hard`;
  - the rest of a visit whose engine fell that far behind;
  - whatever a lost engine had not finished, starting a few seconds before its last ACK as a
    lead-in.
- **Draining.** The drainer sends jobs oldest first, one at a time:
  - to the overflow engine while it is in use;
  - otherwise to the station's engine once its backlog is under `--route-return`.
- **When a job is deleted.** Only once its engine acknowledges the job's END, which means
  every word has been printed. A job sent again after a link loss, or after a restart,
  prints none of its words twice: `JOB.words` lists, synced, every word printed from it,
  by the drain or live by ale-scan's own decoders while the visit was spooled, including a
  word those decoders finish after the job is closed (the last word of the visit in hand at
  a stop), while the job is still there to drain.
- **Jobs that cannot drain.** A job read whole with no visit in it (a crash before its first
  frame) is removed at start; a job that cannot be read is left where it is, with one line.
  A try that gets no ACK progress for 120 s, mid-job or on its END, fails: the link is
  dropped, the job waits 30 s and the jobs after it go first, so one wedged job cannot hold
  the rest. A job that cannot be read at drain time waits and is tried again; a drain cut by
  a stop sets nothing aside. A job goes to `bad/` in its spool directory (one line) only when an engine
  refuses it twice (`ACK_REFUSED`, which ale-engine sends for frames it cannot decode) or it
  fails, before any ACK, on two different engines; a dropped or crash-looping link alone
  never sends it there. `bad/` is no dead end: its jobs go back to the drain at each start,
  and the catch-up moves `local/fallback/spool/bad` into the store with the rest.
- **A spool that cannot be written.** When the store fails, the spool moves to its fallback.
  When the fallback fails too, nothing more is spooled (one line, memory bounded) and the
  visits are decoded in ale-scan. A hung store cannot hold the exit: the spool writer, the
  drainer and the verdict shipper each get 10 s to stop and are left to the process's end
  otherwise.
- **Holding the window.** While a visit is spooled, ale-scan's own exact-frequency decoders
  run on it too. Their activity holds the window as on a visit decoded here, and their
  words come out at once. The engine that drains the job adds what they miss.
- **A visit moved part-way.** When a visit moves to the spool, the engine it leaves keeps
  the words that end a word's length before the move, and the job keeps the rest
  (`SPOOL_CUT`). The same holds for a lost engine's unfinished visits.
- **At the end of input,** ale-scan waits for the spool to drain and for verdicts handed
  over to come back (at most 600 s). On a stop or at a slot boundary (`--stop-at`) it waits
  for none of that: the next run takes over the spool, the verdicts handed over and the
  results, and a slot change takes as long as before. At a slot boundary the overflow engine
  gets no longer than the station's engine and 5 s to finish its last visit; what it has not
  finished is spooled. A job a crash left open is closed and drained at the next start.
  The station's own engine is still waited for at a slot boundary, as it was before this
  routing: a station engine running behind real time (0.4 x in the tests) holds the slot
  change for its backlog (34 to 38 s there). That wait predates the routing and is left as
  it was.
- **Without `--spool`,** a backlog past `--route-hard` stays on its engine, and the visit
  ends on radio time (`--engine-lag-cap`).

**Words** are printed once whichever engine, or the decoders in ale-scan, had them first
(`WordLedger`: same channel, start within half a word). The `engine` field says who decoded
each word:
- `station` for Gangleri's engine;
- `remote` for munin;
- `local` for ale-scan's own decoders, which run while no engine answers and on a spooled
  visit.

**Results back.**
- **What munin sends.** With `--return-files`, munin sends every closed capture, its sidecar,
  its verdict (`modems.json`, `m110a.json`) and its payloads, in its own directory
  (`local/overflow`; what `local/captures` held before is moved once by the migration, never
  sent). A capture's files are listed once in `STEM.outbox` (synced) and go as FILE frames,
  the audio last, then `STEM.done`. A file of the capture that appears after the list is
  written (a verdict that came late) is added to it before `STEM.done`; one that appears
  after `STEM.done` goes on its own, with a `STEM.done` of its own. They go only on the
  station's long-lived link, after its probe's ACK: ale-scan's drain and verdict links do
  not take files (`FEAT_FILES`). A verdict job's files go as `FILE_VERDICT`, for the
  station's own capture of that stem.
- **How Gangleri keeps them.** Gangleri writes each file to `STORE/captures/.NAME.part`,
  checks its size and sha256, syncs it, renames it in and syncs the directory. Only then does
  it send FILE_ACK, and munin deletes its copy.
- **Lost links.** Each file is deleted on munin only on FILE_ACK ok. A link cut part-way, or
  a file refused, leaves the rest of the list, which goes on the next link. munin's copy
  lives only until Gangleri confirms it.
- **A name clash.** A capture of munin's own whose stem the store already has (the
  station's capture of the same second and channel) goes in as `STEM.dupN.*`, N the first
  with no file of that stem; `STEM.dupN` is a stem of its own. The choice is kept on disk
  (`.dupmap` in the results directory) for 48 h from the capture's first file, so every
  file of it pairs, across a restart too and for a verdict after `STEM.done`. A verdict
  job's results go beside the station's own capture.
- **On munin, a verdict job and a capture of its own with one stem** never meet, in either
  order. A job's files are kept in `jobs/` beside the captures (only an engine that takes
  verdict jobs, `--return-files`, has one), where no capture is ever opened; `STEM.job` there lists the names they are stored under and the stem the station
  knows them by, and their results go back under that stem. And a capture never opens a file
  that is there: its WAV is created exclusively (`O_EXCL`), and on a clash it takes
  `STEM.dup2`, `STEM.dup3`, ... munin's own capture goes back whole.
- **Two corners, by design.** A `.dupN` choice expires 48 h after it was made (its
  capture's first file; a use does not extend it): a file of that capture arriving later
  than that (a verdict two days late) is filed afresh, and may not pair. A verdict job's file sent twice (its FILE_ACK lost) is kept once: the
  same name with the same contents is the same file.

**Verdicts handed over.**
- **Marking.** While the station engine's capture hook is more than `--offload-after`
  seconds of capture audio behind (600 s by default on Gangleri), it marks each closed capture
  `STEM.offload` instead of queuing it.
- **Shipping.** ale-scan claims a marked capture (by renaming it to `.offload.sent`) and sends
  its WAV and sidecar to munin as a verdict job. munin's verdict files come back as above, and
  `STEM.done` clears the claim.
- **Taking them back.** With its queue empty, the station engine takes back any marked
  capture not yet claimed (`.offload.local`). A claim that has had no answer for an hour while
  munin is away goes back to the station.

**The station engine's verdict hook** (Application layer, `scripts/ale_engine_station.sh`).
- **What runs.** The hook is the checkout's own `tools/modem_verdict.py`, beside the modules
  it imports (greybeard-ale#25). `~/greybeard-ale/bin` holds one modem tree's files, put
  there together by `scripts/deploy_gangleri.sh` and named in `bin/MODEM_COMMIT`: `m110a_rx`,
  `m110d_rx`, `modem_tx_wav` and `reencode_check.py`. The last two are the 110A content
  check's (`tools/content_check.py` looks for them beside `m110a_rx`). Without them every
  decoded 110A burst is UNVERIFIED, and the launcher says so in one line.
- **The longest capture.** A net slot's recording runs to the end of its visit, at most
  `--max-hold-secs 3600` (`scripts/ale_scan_gangleri.sh`). Data captures stop at 600 s
  (`DataCapture::MAX_S`) and an operator `record` at 900 s. Net recordings stay whole.
- **The hook's limit.** The launcher passes `--on-capture-timeout` from `GALE_HOOK_TIMEOUT`
  (default 2800 s). Measured on Gangleri on 2026-11-29, the scanner running: on a 3598 s net
  recording the hook took 1045 s without the content check (0.29 s per second of audio) and
  1389 s with it (0.386 s per second, five decoded 110A bursts checked). The limit is about
  twice the second figure. The queue is serial: while one net
  recording's verdict runs, the slot's other recordings are more than `--offload-after`
  behind and go to munin as above.

**A link that drops mid-visit.**
- **The visit in hand** goes on in ale-scan from the audio the lost engine had not
  acknowledged, and goes back to an engine within the reconnect backoff. That engine is the
  one a new visit would get: the overflow engine while routing is on, the station's
  otherwise.
- **Visits the lost engine had finished sending but not decoding** are spooled.
- **Captures.** munin keeps a capture that was open for 600 s for the visit's return, then
  closes it and sends it back. A capture can therefore arrive as two parts, munin's up to the
  loss and the station's from the return. No audio is lost.

**With no overflow engine** (`GALE_OVERFLOW=` empty, or no `--overflow-engine`), there is
no routing and one line says so. A backlog past `--route-hard` spools and drains on the
station.

## The data store

- **The store rules.** Captures, the spool and the words follow the store-loss rules of
  `scripts/ale_scan_gangleri.sh`:
  - the store is probed at start and watched while in use;
  - a failed check holds the scanner off it for 60 min;
  - the fallback is `local/fallback/` (`words/`, `captures/`, `spool/`), which holds nothing
    else.
- **The station engine.** `scripts/ale_engine_station.sh` probes the store the same way for
  its captures, and `--captures-fallback` takes over if the store fails while it runs.
- **Catch-up.** At a start where the store passes, `tools/store_catchup.py` moves what the
  fallback wrote into the store before anything writes either side, and logs one line:
  - the launcher moves words, the spool, and the captures and results ale-scan wrote to
    `local/fallback/captures` (under the launcher's `deadline()`, `GALE_STORE_CATCHUP_SECS`).
    When the station's engine is writing its captures there itself, the launcher restarts
    it instead;
  - the station engine's wrapper moves captures at its own start (under `timeout`);
  - the captures' catch-up of each never runs at once (`local/.catchup-captures.lock`), and
    words and spool have a lock of their own (`local/.catchup-words.lock`). Each waits
    10 s for its lock; a catch-up that holds it (hung on the store) makes the other skip
    that set with one line, and the next pass moves it;
  - and every 10 min while everything runs, `ale-catchup.timer`
    (`scripts/ale_catchup_station.sh`, same locks) moves the fallback's words and captures.
- **Captures move whole and finished** (`store_catchup.py --captures`). A capture moves only
  when its sidecar is written, its verdict is not pending (no `.STEM.pending`, which the
  engine's hook holds from queueing to verdict, and no `STEM.offload` marker), nothing of it
  changed in 30 s, and no process has any of its files open, checked right before it moves.
  Its audio goes first and its sidecar last, so a pass cut short never leaves audio that
  looks like a capture still being recorded. A file of a capture whose audio went before (a
  verdict that came late) follows it. A capture is its source and stem: the station's own
  (`local/fallback/captures`, `--captures`) or the overflow engine's, returned while the
  store was down (`local/fallback/results`, `--results`; ale-scan keeps them apart on the
  fallback). Its `STEM.dupN` choice is kept in the store's `.dupmap` as `SOURCE:STEM`, the
  file ale-scan's results writer keeps too; both take an flock on the store directory for a
  choice and write through tmp names of their own. A capture gets `STEM.dupN` only when
  another capture owns the stem (its audio or sidecar is there, or another source holds
  that N). The station's files that come without their capture's audio and sidecar (a
  verdict job's result that landed on the fallback while its capture was already in the
  store) choose by the entries alone, as the results writer does for a verdict, so they
  join the station's capture there; a verdict alone in the store joins the capture that
  follows it. A choice is not refreshed by use. A `.dupmap` line that is not
  `SOURCE:STEM N TIME` is skipped, counted in the log, and dropped at the next write. Nothing is ever placed over a file: files go in by link, which fails on
  a name that exists, and the store check makes a hard link, so a store without them is not
  used. A file dated ahead of the clock (a clock step back) settles once it has not changed
  over 30 s of monotonic time. With one plan
    and no failure there is no next start, so this is what moves results a store hiccup left
    in `local/fallback/`.
- **A live day file is never replaced.** The scanner's day log (`tools/daylog.py`) writes each
  line under an `flock` on its day file, and opens the file again if it was replaced under
  it. A catch-up appends the missing lines to today's and yesterday's day files under that
  lock; only older day files, which no day log writes, are rewritten in time order. The
  migration's append to today's file takes the same lock, and the migration holds the words
  catch-up lock (`local/.catchup-words.lock`) while it merges day files.

  Each file is copied, synced and checked before the original is deleted. Word lines go in
  once each (appended to a live day file, merged in time order into an older one). A move
  that dies at any step and runs again loses nothing and doubles nothing.
- **What reads only the store.** The core reads only the store, so data in `local/fallback/`
  is invisible to it until the catch-up runs.

## Records on Gangleri

Alex ruled on 2026-11-26 that everything stays on Gangleri and that munin is only extra
compute.

- **LQA.** User unit `ale-lqa` (`scripts/ale_records_station.sh lqa`) follows the scanner's
  day word logs into `lqa.sqlite` (`tools/lqa_db.py --words-prefix`).
- **Health.** `ale-health.timer` runs `tools/ale_health.py` every 5 min and writes
  `health.json` and `health.log`.
  Its output goes to the journal. A warning exits 3, which the unit lists as a success
  (`SuccessExitStatus=3`), so the journal shows `WARN` and its reasons, not a failed unit; a crash
  (exit 1) stays a failure.
- **Where they write.** Both write to the store (`install_scan_unit.sh --lqa`, `--health`)
  under the same rules. While the store is down they use `local/fallback/lqa` and
  `local/fallback/health`.
- **Catch-up.** At a start on the store, the fallback's LQA rows are merged in
  (`lqa_db.py --merge-from`, each row once) and its `health.log` is appended.
- **Verdicts pending at a stop.** The engine marks each capture or verdict job it queues for
  its hook (`.STEM.pending`) and clears the mark after the verdict; at its next start it
  queues every marked one again, clearing first what the cut run left (partial payloads, a
  half verdict). An engine started without a hook leaves the marks: a marked capture still
  owes its verdict, so it stays (the outbox and the catch-up wait on it) for the next
  engine with a hook, or for `modem_verdict.py --pending DIR --marked`, which runs marked
  ones too and clears each mark once its verdict is written. An engine with no hook
  (`deploy_engine.sh --no-modems`) holds a marked capture 2 h from its mark, then returns it
  without a verdict, as it returns every capture of its own, and the mark goes.
- **A verdict job cut short.** A verdict job whose sidecar came and whose WAV never did (the
  link dropped between them) leaves its sidecar in `jobs/`; the engine removes it after
  2 h. The station still has the job and sends it whole again. `modem_verdict.py --pending`
  (unit `ale-verdict-pending` on munin) looks in `jobs/` too and, without `--marked`,
  leaves the marked ones to the engine.
- **An engine without a hook takes no verdict jobs.** It refuses each (FILE_ACK not ok),
  so the station keeps the job (`STEM.offload`) and its own engine takes it back when
  idle; ale-scan asks that engine again only after 10 min.
- **The word log of record** is the scanner's day log on the store, and it holds every
  engine's words. No engine keeps a word log of its own: the station engine's stdout and
  munin's both go to `/dev/null`.
- **munin** runs only the overflow engine (`deploy_engine.sh`: `--return-files`, nice 19,
  idle I/O). Its `ale-lqa` and `ale-health.timer` are stopped and disabled.
- **One-time migration.** `scripts/migrate_munin_records.sh`, run from saga, moves what munin
  held into the store:
  - it copies `words.jsonl`, `lqa.sqlite` and `captures/` with a sha256 check at each hop;
  - `tools/merge_records.py` on Gangleri merges the words by day (today's file is only
    appended to), each word once as the ledger has it (same channel, start within half a
    word, in its day's file or the days either side), and the LQA rows, each once, and moves
    the captures;
  - a file that has gone since it was listed stops it with a FAILED line, nothing removed;
  - it checks counts and sha256, and only then removes munin's copies.

## What the station's engine exposes

| What | Where | The core reads it |
|---|---|---|
| GALF link for ale-scan | TCP 127.0.0.1:7373 | no |
| Status, every 10 s | `local/engine_status.json`. The fields the core reads are unchanged; `tag`, `connections`, `captures_dir`, `hook_queue`, `hook_backlog_s`, `outbox_waiting` and `returned` are added, and `front_end` adds `route`, `station_backlog_s`, `spooled_visits` and `spool_jobs` | yes, as GALE-DIR/engine_status.json |
| Words | through ale-scan and daylog into `$GALE_WORDS` (the engine's own stdout goes nowhere) | yes, from the word log; it counts `"engine":"local"` words, and `station` is a new value |
| Captures and verdicts | `$GALE_CAPTURES` on the store, `local/fallback/captures` while it is down | yes, through its `--captures` |
| LQA database | `$GALE_LQA/lqa.sqlite` on the store, `local/fallback/lqa` while it is down | yes, as GALE-DIR/lqa.sqlite (read only): its `lqa-db` key must name the store's |
| Health | `$GALE_HEALTH/health.json` on the store, `local/fallback/health` while it is down | yes, as GALE-DIR/health.json: its `health-file` key must name the store's |
| Scan-log lines | unchanged for the station engine; the overflow engine's lines start `ale-scan: route:` | yes: `decoding on engine`, `; decoding here` and `, engine, peak` keep their meaning |

## Install order

The scanner and both engines change together, with the scanner stopped across both:

1. On Gangleri: `systemctl --user stop ale-scan`.
2. munin: `scripts/deploy_engine.sh` (overflow engine, `--return-files`).
3. Gangleri: `scripts/deploy_gangleri.sh`, then `scripts/install_scan_unit.sh PLAN ...`,
   which restarts the station's engine and starts the scanner last.
4. Once, from saga: `scripts/migrate_munin_records.sh`.

Why together: an older scanner reads a newer engine's `ACK_REFUSED` as a count of samples,
and an older engine serves one front end at a time, so a newer scanner's spool drain
cannot reach it while the live link holds it.

## Limits

- **Visits ended on radio time.** A visit on an engine that trails by more than
  `--engine-lag-cap` (5 s) ends on the radio's time when its reported activity is quiet. A
  call that runs past that point is cut in two, and the word that straddles the cut is lost,
  whichever engine decodes it. Routing keeps the station's backlog low so this is rare; it is
  how ale-scan already treated a lagging engine.
- **The fallback decoders search the exact frequency only.** While ale-scan decodes a visit
  itself, because every engine is gone, it searches the exact frequency only. It does so until
  an engine is back, at most the reconnect backoff.

## Later: gale-rx

gale-rx can plug in without rework. It would send its single-channel audio as GALF jobs
(VISIT with one channel, AUDIO, END) to the same engines and spool, through
`src/decode_route.h`'s `Link`, `SpoolWriter` and `Drainer`. Its words and FILE results would
come back the same way.

## Tests

- `tests/decode_route_unit.cpp` covers the hysteresis, the ledger, the spool's failover and
  crash adoption, a broken spool, words noted in a job, empty and set-aside jobs, FILE
  frames, the `.dupN` stem, sha256, and that each fsync happens.
- `tests/decode_route_test.py` runs two ale-engines with `--pace` and a cuttable link. Its
  cases cover routing, a link cut mid-visit, spool and drain, results back, verdicts handed
  over, no overflow engine, words once across a restart with jobs left (W), an empty and a
  refused job (B), and a slot boundary with a verdict unanswered (T).
- `tests/engine_outbox_test.py` cuts the link after each file of a capture, refuses a file,
  and checks that files go only on a link that takes them.
- `tests/test_deploy_engine.py` checks munin's unit from a dry run.
- `tests/test_store_catchup.py` covers the catch-up, including a crash at every step.
- `tests/test_ale_scan_gangleri.py` covers the launcher, the station engine's wrapper and
  the three units.
