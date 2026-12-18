# The round-trip test: T0 to T3

One command runs each tier of the round-trip test, the same way every time, and writes one summary
(ROADMAP.md section 4.1, rule 9). Read the summary, fix the cause it names, and run the same command
again. Nobody runs a leg by hand.

The round trip itself is `apps/gale-web/e2e-roundtrip/`, run by Playwright
(`playwright.roundtrip.config.ts`). It drives two stations, A and B, each a `Station { ui, api }`
(`station.ts`). A sends to B, A's outbox follows the core, B's in-box shows the message, B opens it,
MSG-VIEW shows how it was heard, B sends the receipt, and A's outbox shows it (`roundtrip.ts`,
`STEPS`). At every step the screen is checked against the core's reply, and every reply against
`core-api.json`. A station's `ui` is either a Playwright page (`PlaywrightUI`) or the kiosk's own
chromium, reached through its relay (`RelayUI`, `relay.ts`). The relay adapter uses only the
DevTools methods `gale-kiosk-walk-relay` allows, read from the relay's own `METHODS`.

`tools/agent_walk.py` starts each tier, reads the stations with fixed read-only checks, and writes
the summary.

## Tiers and commands

| Tier | Where | Command |
|---|---|---|
| T0 | saga | `python3 tools/agent_walk.py t0` |
| T1 | saga, one appliance-core `--loopback-pair`, then the controller stand, then the reply-windows stand | `python3 tools/agent_walk.py t1` |
| T2 | saga or Gangleri, both stations, read only | `python3 tools/agent_walk.py t2`, or `systemctl start gale-roundtrip-preflight` on Gangleri |
| T3 | Gangleri, on air into the dummy loads | `systemctl start gale-roundtrip`, or the kiosk's Run test entry (STEPS, `r`, shown only on a station with the unit) |

- **T0** runs the static checks: gale-web's copy of `core-api.json` and its generated types, the
  testids, `tsc -b`, `vite build` (vitest's offline check reads `dist/`), vitest, and this runner's
  own tests (`tests/test_agent_walk_run.py`, `tests/test_agent_walk_tiers.py`). On a fresh tree with
  no `node_modules` it runs `npm ci` first.
- **T1** takes no flag. It first finds or makes every input it needs (`tools/t1_inputs.py`), then
  runs two gates on its modem programs: the Appendix A transmit loopback (`tests/test_appa_tx.py`,
  `docs/appa-tx.md`) and 110D WID 0 on ITU Poor at its Table D-LXIV value, -1 dB, with the Long
  interleaver and a 20-super-frame preamble, every bit right (`tests/test_m110d_wid0_poor.py`, #23).
  Then it builds gale-web's `dist/`, starts one `appliance-core --loopback-pair` here (A on web 4101 and
  API 4110, B on 4102 and 4111), runs the round trip's T1 tests on it, and then runs the round trip
  on the controller stand (`tests/rt_stand.py`). Last it runs the reply-windows stand: the same two
  stations with the 5066 air on the Appendix A transmitters' simulated audio, its round trip, then the
  live ALE and 5066 reply windows, A calls B and B calls A (`docs/test-procedure.md`, choice 6). The
  inputs, each used when given, else kept, else made:

  | Input | Given by | Else |
  |---|---|---|
  | gale-web dependencies | `apps/gale-web/node_modules` | `npm ci` |
  | Playwright browser | `GALE_CHROME` (a browser binary) | the browser the installed Playwright drives (`chromium-headless-shell`), in `PLAYWRIGHT_BROWSERS_PATH` (default `.t/pw`), installed there; its program goes to the stand's pages as `GALE_T1_BROWSER` |
  | appliance-core binary | `--core BIN` or `GALE_CORE_BIN` | built from phoenix_nest_mars at `saga/feat/appliance-core`, fetched first, and kept in `.t/t1/core/<commit>` |
  | services fixtures | `--services-from DIR` or `GALE_CORE_SERVICES` | that core commit's `src/appliance-core/tests/fixtures/services`, kept beside its binary |
  | modem programs (`m110_lan`, `m110a_tx_file`; the WID 0 gate needs `m110d_tx`, `m110d_chan` and `m110d_rx` too) | `--modem-bin DIR` or `GALE_MODEM_BIN`: DIR holds them, or DIR/bin does (`tests/rt_stand.py build DIR` makes DIR/bin) | built from this tree's `third_party/m110-modem` and kept in `.t/t1/modem/<key>/bin` |

  **Which core.** T1 runs the core `tests/ci.sh` tests: `saga/feat/appliance-core`, the default of
  `tests/ci.py`, fetched into `/home/rayven/phoenix_nest_mars` (`CI_CORE_REPO`) before every run.
  It uses the same fetch and build code, in a worktree of its own at `.t/t1/core-src`. A failed
  fetch is a missing input: T1 never runs a core that may be stale.

  **What is kept.** A kept core is used while the ref still names its commit; a kept modem build is
  used while its key holds, a hash of the modem sources as this tree holds them (committed or not)
  and of rt_stand's build recipe. A new commit or key is built once, and the inputs kept for the old
  one are removed. The browser is kept by Playwright's own versioned directory. `.t/` is the
  checkout's local scratch, which git ignores.

  **When an input cannot be made**, t1 makes or checks every other input anyway, then exits 2 with
  one message that names each missing input and why. It names a tool that is not on `PATH`, and a
  package that cmake does not find (for example `cmake finds no SQLite3: apt install libsqlite3-dev`),
  by its apt package. Nothing else runs. The logs are in the run's directory, `local/test-results/T1/runs/<run_id>/`.
  Each input, and how it was had, is one step of the summary's `inputs` phase.

  `--use-running` uses a pair that is already up, and needs no core, services or modem. It runs no
  controller stand and no reply-windows stand, so it records the reply-windows stand as a failed step and
  exits 1;
  `--no-build` keeps the `dist/` that is there. t1 never passes `GALE_A_RELAY` or `GALE_B_RELAY`
  on, even when they are set. The pair works the one table in the services directory that is
  worked, sends and needs no identity file (`keying.identity_file` null), because a service with
  one makes MAIN ask for its call. t1 sends the round trip in that service.
- **T1's ALE case** runs on the controller stand after its round trip (`run_ale_case` in
  `tools/agent_walk.py`). It is a walk, as the ALE leg is (`docs/test-procedure.md`, 4a), on a headless page
  of each stand station's own gale-web (`StandIO`: `GALE_CHROME`, else the browser T1's inputs found or
  installed, `chromium-headless-shell`, the one the Playwright legs launch, keyed through Runtime.evaluate and
  Input.dispatchKeyEvent as a kiosk walk is). Its Chromium gets a short TMPDIR of its own (in `XDG_RUNTIME_DIR`,
  else `~/.cache`, never under /tmp), so its singleton socket's path fits under a long TMPDIR. Every act is a
  key; every result is read from the screen's text. The cores' `steps` and `ale_calls` are read only to confirm
  a screen, and the stand's air records only to time and count what was keyed. Since 2026-12-01 the call goes
  the ALE leg's way (Alex: Har calls, Gangleri scans): B is the radio head shaped as Har (`tests/rt_stand.py`:
  `plans/radios-har.json`, no gale-key, a fake Pi for draws-setfreq, the DUMMY LOAD marker and draws-send) and
  calls with a scanning call; A keys through gale-key and answers. The stand has no scanner, so A is parked on
  the channel. The stand's air is channel-aware: a burst is heard only by a station whose radio is on the dial the
  sender keyed on. In order: SETTINGS on both pages reads `ALE answers: off` (`ale_answers_walk`, the ALE leg's
  first read); each call from BOOK goes through `l`'s pick of channel, its first row (the radio's channel as now:
  the stand has no scanner, so A hears only the channel it is parked on; Alex, 2026-12-01: "BOOK picks the
  channel"); with A's ALE answers off, B's call from BOOK fails (`no response`), A's BOOK shows the call it did
  not answer (`no standing grant for ale`), and nothing of A's is keyed; A's ALE ANSWER is granted in STEPS by
  keys, and SETTINGS then reads `ON` at A and still `off` at B; B's call links, both BOOKs show it, and A's answer
  starts within Twr + Tdrw of B's call; A sends to B on the link (Playwright), riding its answer claim, and while
  it rides, MAIN on both pages shows the link up (B's `ALE link up: <A> (this station called) ...`, A's `ALE link
  up: <B> (it called this station) ...`; `docs/ale-link.md`, "MAIN's link line"); B ends the link from BOOK and
  its TWAS is keyed through draws-send; MAIN on both pages shows `ALE link ended: ...`. `ale_calls` confirms each
  MAIN line.
- **T2** reads both stations and changes nothing. It runs deploy verify and the named preflight
  checks below. It never keys, touches no screen and needs no unit.
- **T3** keys both radios. It is refused unless it runs inside `gale-roundtrip.service`: the test
  is `INVOCATION_ID` set and that unit in `/proc/self/cgroup`. In order, it:
  1. runs the same preflight as T2;
  2. reads the dummy load on each station;
  3. reads the services each station works, and brings both kiosks home;
  4. sets station A (Gangleri) to work the run's service alone, from its services editor, so its
     transmitter parks on that service's send channel, and checks the park (stage 3 item 14: the
     park holds until ALE, stage 4);
  5. checks that each station's name, as its core reports it, is the address the preflight found
     in the other station's book;
  6. runs the round trip's T3 test, and nothing else, both ways: A to B, then B to A, on both kiosks
     through their relays, sending from the screens (Ctrl+Enter, K, each answered y);
  7. runs RESTORE.

  Running it twice is the same command run again; the test itself runs each leg once.

  t3 sets the test's `GALE_A_RELAY` and `GALE_B_RELAY` itself, from each station's relay socket,
  and `GALE_A_API` and `GALE_B_API` from each station's line API. On its own station it uses
  that station's sockets. To reach the other station it uses an ssh forward of its own.

`--summary-dir DIR` puts the summary somewhere else.

## The values a run needs

T2 and T3 read `GALE_RT_<NAME>` from the environment, or `--set NAME=VALUE`. Both need
`GANGLERI_ADDR` and `HAR_ADDR`.

- `GALE_RT_SERVICE` names the run's service. When it is not set, the service is the one both
  stations' cores list (`services_list`, from their tables) as worked and able to send. None, or
  more than one, is refused with exit 2 before the first check. No service is named in the runner
  (ROADMAP section 4, "Services, not worlds"; #43).
- `GALE_RT_WAIT_MS` sets how long the T3 test waits for each step: 60 s when not set, and never
  more (ROADMAP 4.1 rule 5).

Under the units they come only from the root env file, `/etc/greybeard-ale/gale-roundtrip.env`
(ROADMAP 4.1 rule 9; docs/deploy-station.md, "The round-trip units"). No address goes in the repo.

Gangleri is station A. Leg 1 goes from Gangleri to Har, and leg 2 from Har back to Gangleri, each
with its receipt.

## The dummy load is read, never supplied

The operator confirms the dummy load once on each station's kiosk, SETTINGS > STEPS, and it holds
until it is cleared. T3 only reads it: the `dummy` check reads `steps.dummy_load.ok`. If it is not
confirmed on either station, the run is refused with exit 2 before any screen is touched, and the
first failure reads `dummy load not confirmed: <station>`. Nothing in the runner renews the
confirmation, answers its question or supplies a value for it.

## The named checks

The host side is a fixed table in the runner, and a check is named, never a command. Every check
is read-only, and its output is masked. T2 and T3 run them in this order, and stop at the first
failure: `manifest`, `kiosk`, `core`, `sis`, `live110a` and `tables` on Gangleri and then Har;
`book` on each for the other's address; and `park` on Har.

| Check | Passes when |
|---|---|
| `manifest` | `scripts/deploy_station.sh --verify` exits 0: every running file matches the deploy manifest and the checkout. The `manifest_id` goes into the summary |
| `kiosk` | a display output reads `connected` under `/sys/class/drm`, and the kiosk relay lets a walk in within 8 s |
| `core` | `status` is ok and `keying.controller` is `answering` |
| `sis` | gale-rx's control `status` lists the service among its SIS sockets, with no why |
| `park` | a transmitter is on the service's send channel |
| `book` | an address-book row in the service holds the other station's address |
| `live110a` | the live-110a status file says `dte_up`, `lost` 0, and was written under 30 s ago |
| `tables` | the core's `--check`, and each running gale-rx and gale-key loader (`services.py check`, with that process's services directory), exit 0 |
| `dummy` | T3 only: `steps.dummy_load.ok` is true; otherwise the run is refused, exit 2 |

## The home step and RESTORE

Before the round trip, and again in RESTORE, t3 brings each kiosk home to MAIN in the Operate
layer, from wherever the operator left it. It first waits up to 25 s for the page to show its core
linked (the frame's `data-link` reads `up`), and presses nothing on a page that is not. It presses
only three keys:

- **Escape**, while a question is open. A question takes every key but y as No, so Escape never
  confirms or keys.
- **F10**, off MAIN.
- **F8**, on MAIN in Station setup.

It never presses y, Enter or a letter. A kiosk that does not come home in 60 s is named in the
summary.

## Station A's services: SETUP and RESTORE

SETUP and RESTORE set station A's services the way the stage 3 suite's walks did, as the operator
does it, from MAIN in the Operate layer:

1. F8 (Station setup), F10 (MAIN), `x` (SETTINGS), `s` (the services editor).
2. On each row to change, Home, then ArrowDown until that row is selected, then Space.
3. Ctrl+Enter, and the question "Set it?". The y goes only to a question whose "Turned off" and
   "Turned on" lines name exactly the rows changed, and only after the question's arming time.
4. The setting read back.
5. F10 and F8, back to MAIN, Operate.

Each row is found by the name its table gives it (`display_name` in the core's `services_list`). No
service is named in the runner. SETUP only turns services off: a station that does not work the
run's service fails SETUP, and nothing is pressed. A kiosk that is not on MAIN, Operate gets no key.

RESTORE always runs once T3 is past its refusals: after a failure, an interrupt (SIGINT, SIGTERM) or
a driver error. In order, it:

1. brings A's kiosk home and reads A's services, recording them;
2. brings B's kiosk home and reads B's services, recording them.

It puts nothing back. SETUP's services edit stays as the run leaves it, because the station setup
stays until Alex says otherwise (ROADMAP 4.1 rule 12; `scripts/deploy_station.sh --fresh` sets each
station up). A kiosk that does not come home, or services that cannot be read, fail RESTORE and are
named. A second signal during RESTORE stops it.

## Rule 5: every wait 60 s, and final states end it

Every wait of the round trip is held to 60 s (`CAP_MS`, `capWait`). Each wait on an out row ends at
once when that row, or the receipt the other station sent back, is refused, failed, cancelled or held
(`failFast`, `waitOut` in `e2e-roundtrip/roundtrip.ts`). The failure names the row, its state and
the core's last error.

### ARQ confirms follow the node

The ARQ message and receipt waits (`arqTrip`) are not held to the 60 s cap and carry no computed budget. The
walk follows each request until the 5066 node confirms it (EVENTS shows the confirmation) or rejects it
(`failFast`, judged as a reject: the link-quality watch first, #190). The node's own timers decide the
outcome: `ack_wait_ms` and `ack_wait_tx_pct` (STANAG 5066 Annex C, C.7.5.6), `link_timeout_ms` (C.7.5.2.1) and
`confirm_wait_ms`, which starts once every D_PDU is acknowledged (Annex A, A.2.1.7). `arq_ctl`'s status reports
`confirm_wait_ms`, `ack_wait_tx_pct` and, per request, its phase (awaiting ACK, awaiting delivery confirmation,
confirmed, rejected) with the node's reject reason. A confirmed request whose screen shows nothing still fails.

Runner policy, not protocol: the walk keeps one observation timeout per confirm wait, `link_timeout_ms +
confirm_wait_ms + 30 s` of the node's effective values (`OBSERVE_MARGIN_MS` in `tools/ale_leg.py`, set in
`GALE_RT_ARQ_MESSAGE_OBSERVE_MS` and `GALE_RT_ARQ_RECEIPT_OBSERVE_MS`). When it expires the walk reports
`observation timeout` with the last request state. It is never a FAIL and never link loss.

Playwright runs in a process group of its own. On an interrupt the whole group is stopped before
RESTORE connects, so nothing still holds a kiosk relay. A relay serves one walk at a time.

## Masking

Everything the runner prints, logs or writes is masked: frequencies, calls and serials. Before T2 or
T3 shows anything, it reads each station's own call and every address its core holds with
read-only calls, and masks those exact strings too. If it cannot read them, it stops (exit 3).
After the T3 test, t3 rewrites every text file the test wrote under the run's directory through
the same mask. It deletes any picture, because a picture cannot be masked.

## The summary

| Tier | Path |
|---|---|
| T0, T1, and T2 or T3 from saga | `local/test-results/<tier>/` in the checkout |
| T3 under its unit, and T2 under the preflight unit | `/var/lib/gale-roundtrip/` |

Each run writes `last.json` and `last.txt`, and keeps the one before as `prev.json`. `t2 --stem
preflight`, as the preflight unit runs it, writes `preflight.json` and `preflight.txt` (the one
before as `preflight.prev.json`). The core's `roundtrip_status` reads those beside T3's `last.*`.
Each run's logs and the round trip's own results are under `runs/<run_id>/`. The `.txt` is at most
40 lines.

The `.json` holds these fields:

- `run_id`, `tier`, `suite` (the run's name), `started`, `ended` and `seconds`.
- `result`: `pass` or `fail`.
- `first_failure`: `{phase, walk, step, reason, last_event}`.
- `versions`: `{commits, manifest}`, where `manifest` holds each station's `manifest_id`.
- `phases[]`: `{name, result, seconds, steps}`.
- `restore`: `{result, before, after}` for T3, where `after` is read back.
- `logs`.

Every value in the summary is masked.

## Exit codes

| Code | Meaning |
|---|---|
| 0 | every phase passed |
| 1 | a check or a round-trip step failed |
| 2 | a bad command line, or refused: a missing value, an on-air run outside the unit, the dummy load not confirmed |
| 3 | a driver error, or interrupted |

## Tests

```
python3 -I tests/test_agent_walk_mask.py
python3 -I tests/test_agent_walk_run.py
python3 -I tests/test_agent_walk_tiers.py
python3 -I tests/test_kiosk_walk.py
```

`apps/gale-web/e2e-roundtrip/logic.spec.ts` runs in every T1, with fake stations: rule 5's 60 s cap
and its fail-fast on each final state, and both ways (leg 2 B to A, after a passing leg 1 only).

`test_agent_walk_tiers.py` holds T2's and T3's rules with every station link faked, since neither
tier can run off the stations:

- the on-air refusal;
- the read-only dummy load;
- the named checks and their order;
- RESTORE through a failure, SIGINT and SIGTERM;
- the home step's keys;
- SETUP's services edit on a fake services editor, with the old walks' keys, and RESTORE putting nothing back;
- what t3 hands the T3 test;
- the masking of what it wrote;
- the summary writer.
