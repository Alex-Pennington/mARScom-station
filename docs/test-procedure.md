# The test procedure: fresh stations, T2, T3

The commands of the on-station test, in order, and where each one runs. `scripts/test-menu.sh` runs them from a
menu on saga. `tools/fresh_station.py` says what `--fresh` does, step by step. The two stations are Gangleri and Har.

This page describes the menu and the tools in this repository. Some files they use are not here:
`tools/agent_walk.py` (T0 to T3 and the kiosk walks), the `apps/gale-web` tests, and `tools/link_quality.py`, which is
in mARScom-link. What only those files could confirm is left out.

`SAGA-CHECKOUT` is the checkout on saga that the menu runs from. `scripts/test-menu.sh N` runs choice N once and exits
with its code. Each choice's log is in `local/test-menu/`. The menu asks nothing: a precondition that is not met is a
non-zero exit with the reason.

Which commit runs depends on whether the checkout holds `tools/suite_release.py`, as this repository does:

- **With it**, the menu checks the checkout and its paired core against the published mARScom pair
  (`tools/suite_release.py`) and exits 2 when they differ. It exits 2, with no message, when `GALE_CORE_BIN`,
  `GALE_CORE_SERVICES` or `GALE_DEPLOY_COMMIT` is set, or with `--dev-branch`. It publishes no mode
  results.
- **Without it**, the menu fetches saga and brings the checkout to saga's main, then runs the menu as main has it. It
  refuses with exit 2, and runs nothing, when a tracked file is changed (but valid generated `docs/mode-table.jsonl`
  and `docs/mode-table.md` at the current commit), when the checkout holds a commit that is not on saga's main or is
  on another branch, or when saga cannot be fetched. An untracked file does not count. A moved `.ai-rules` pointer
  does not count; a changed file inside `.ai-rules` is refused when the pointer has to move. A move that fails is
  tried once more. Only here does the pinned bisect work
  ([the harness guide](harness.md#pinned-station-bisect)).

| Choice | What runs |
|---|---|
| 1 | Status: round trips running, Har's DUMMY LOAD, the last T2 and T3 |
| 2, 3, 4 | `--fresh` on both stations, Gangleri alone, Har alone (section 1), then the off steps on each station started |
| 5 | T2, through the preflight unit on Gangleri (section 2) |
| 6 | The whole run ("Choice 6: the run in order") |
| 7, 8 | Show the last T3 summary; show the tail of the last `--fresh` log |
| 9 | The ALE leg alone (section 4a), then the off steps |
| 10 | The idle CPU notice check (`tools/idle_cpu_leg.py`); it keys nothing |

`scripts/test-menu.sh steps NAME...` runs choice 6's steps by name, with choice 6's refusals and its end.

## First send on the real kiosk (row 3.3)

**Never queue first-send-live.** Choice 6 and mode-matrix print it as skipped, and a named step chain that holds it is
refused. On an encrypted station a reboot needs a person at the host to enter the disk passphrase.

1. Before a test reboot, run `python3 -I tools/first_send_live.py --check-disk gangleri` on saga (use `har` for Har).
   It reads whether the station's root disk is encrypted. If the check fails, do not reboot.
2. Arrange an attended reboot. Leave the kiosk as it starts.
3. In an interactive terminal on saga run `scripts/test-menu.sh first-send-live --station gangleri`, or
   `--station har`. Neither command reboots a station.

The step must start within 300 seconds of boot. On an encrypted root the time counts from systemd's activation of the
root mount (`-.mount`), so the passphrase wait is not in it. On a plain root it is the kernel's uptime. The core and
the kiosk units must both be active.

**The first send after a restart is in EMCON.** The operator first presses F11, reads the question and presses y. These
two keys count: the first send must be confirmed in at most 11 key presses. This step is always that case. With EMCON
released already the limit is fewer than 10, and the keyboard test on the stub core proves it. Both questions stay. The
evidence file names its case in `after_restart`. A file without it is refused.

## Installed stations

A station set up by `scripts/install.sh` has `~/.local/state/marscom-install/installed.record`, or `owns-core`
beside it after a run that did not pass. The test never sends the old deploy to it: `deploy_station.sh --fresh`
refuses it. Sections 1, 4 and 6 of this document describe deployed stations only.

### The fresh setup

Choices 2, 3 and 4, `steps fresh-gangleri`, `steps fresh-har` and the first two steps of choice 6 and
`mode-matrix` run `python3 -I tools/fresh_station.py run --host STATION` on saga. A station that cannot be asked how
it was installed is refused before anything is written.

- **The station files.** One directory holds one folder per station, each what `scripts/install.sh --station-files`
  takes. It is `--station-files DIR`, else `GALE_INSTALL_STATION_FILES`, else
  `~/.local/share/greybeard-ale/install-station-files`. The files go to the station over ssh stdin into a directory of
  mode 700, which is removed at the end on every path. Their values are masked in every log line.
- **The order.** The index's published pins, no round trip on either station, the station's `~/mARScom-station`
  checkout moved to the index's `mARScom-station` pin (tracked edits refuse), `scripts/install.sh --fresh
  --station-files DIR`, `installed.record` and the station's verdict, the controller and keyers started, WWV and the
  scanner, DUMMY LOAD, ALE ANSWER, the untouched units, then T2 on that station alone.
- **ALE ANSWER and EMCON.** Each start of the core is in EMCON, and only the operator releases it. So `--fresh` grants no
  ALE answer then, says so, and goes on. It never releases EMCON. ALE answers stay off until the operator releases EMCON
  (F11) and grants them in SETTINGS > STEPS. EMCON by another cause at this step fails the setup. T2 then proves that no
  ALE answer and no standing grant is on. In choice 6 the ALE leg grants them by keys on both stations after the release.
- **The screen.** `--screen monitor|none` passes to `install.sh`. Without it a station whose kiosk unit is enabled
  keeps its monitor screen.
- **The records.** `install.sh --fresh` compares them. A `RECORDS BREACH:` line or an exit that is not 0 fails the run.
- **Needs on the station.** Passwordless sudo, and the SDRplay driver where the station files name a receiver.

| Exit | Meaning |
|---|---|
| 0 | Set up, verified, checks passed, T2 passed on this station |
| 1 | A step failed, or a records breach. Read the log |
| 2 | Refused before anything changed, or T2 was refused |
| 3 | T2 failed with a driver error |

The log is `local/fresh/<station>-<UTC>.log`, and the T2 summary `local/fresh/<station>-<UTC>-t2/last.txt`.
`--dry-run` sends no file and changes nothing.

Choice 6, `steps` and `mode-matrix` run on installed stations when both are installed. One installed and
one deployed is refused.

**The station itself** (`tools/station_read.py`, `install_state`). All of these must hold:

- The user unit `appliance-core` is active.
- `install.sh --verify` exits 0.
- The sources it was installed from (`~/mARScom-station`, or the install's own copy when the record names
  its pin) have no tracked edit, and their `tools`, `plans` and `scripts` files are byte for byte what is
  installed.
- Every pin in `installed.record` is the pin in the index's published `station-pins.txt`.
- The station commit is the index's `mARScom-station` pin. One difference from the pin is accepted: in
  `tests/`, `docs/`, `.github/`, top-level `*.md` and `tools/harness_targets.json` only. No station runs
  those. The run prints `TESTS-ONLY DIFFERENCE`, both commits and the paths.

**T0 and T1.** They run first, on the computer that runs the menu, and no station takes part. GitHub's test results are
not used. A tier that has passed on the same station tree and the same core is not run again. If one fails, choice 6
and `mode-matrix` stop before any station is touched. `steps NAME...` and `harness.py` single targets test one piece.

**A step not run.** Choice 6 and `mode-matrix` cannot exit 0 when a step is not run or not proven.
`T6_NO_T0_T1=1` and a leg that says `not run` give an exit that is not 0.

**The screens.** An installed station has no walk relay. saga drives its screen with a headless Chromium
through ssh (`agent_walk.py`, `InstalledScreen`); the legs open a station the same way
(`station_read.install_of`). The browser is `GALE_CHROME`, else the newest headless shell under
`~/greybeard-ale/.t/pw`. With neither, the run is refused before anything.

**The live view.** Choice 5, choice 6, `steps` and `mode-matrix` start `agent_walk.py view` when the menu has a
terminal. It prints an ssh command and a page address there, never into the log. A view that does not start
changes nothing.

**The order.** T2 on both stations (choice 5 is that T2 too), then T3 from saga (`fresh_station.py t3`, which
gives `agent_walk.py t3 --from-saga` the values from the bare files; the menu holds the station lock; the summary
is in `local/test-results/T3`), then the legs. The walk has 1 hour; then it is stopped, has 360 s for RESTORE, and is
killed. A walk that reaches the limit is a FAIL. The end steps are those of every run: EMCON, ALE answers and
standing grants off, WWV given back.

**NOT RUN.** A step the installation cannot run prints `NOT RUN` and the reason, and the run's exit is not
0. The later legs still run. The RLSU step needs `ale3g-gen` and `ale3g-decode` on the station: it reads
their paths from `gale-rx.conf`, then beside `ale-link`, then in `~/greybeard-ale`.

A step that restarts `appliance-core` restarts it in the scope where the unit exists.

## 0. Before you start

- No test is running. `--fresh` refuses while `gale-roundtrip` or `gale-roundtrip-preflight` runs on either station.
- Both radios are on their dummy loads.

## 1. Set both stations up from blank (saga)

```
cd SAGA-CHECKOUT
scripts/deploy_station.sh --fresh --host gangleri
scripts/deploy_station.sh --fresh --host har
```

- Run Gangleri first and Har second, as the menu does.
- Each run backs up the station, sets it up from the setup files and deploys. Then it runs T2 on that station alone.
  With `tools/suite_release.py` it deploys the published station and core pair. Without it, it deploys the checkout's
  commit, which must be on saga's main, and the core at saga's `feat/appliance-core`.
- The setup files are the master on saga, `~/.local/share/greybeard-ale/station-bare-files/`. Use `--bare-from DIR`
  for another folder.
- `--dry-run` checks the plan from saga. It sends nothing to the station and does not run T2.

| Exit | Meaning |
|---|---|
| 0 | Set up, records held, T2 passed on this station |
| 1 | A step failed, the station records were breached (`RECORDS BREACH`), or T2 failed. Read the log |
| 2 | Refused before anything changed (the log's `REFUSED` line says why), or T2 was refused |
| 3 | T2's own exit 3, a driver error |

- Log: `SAGA-CHECKOUT/local/fresh/<station>-<UTC>.log`
- T2 summary: `SAGA-CHECKOUT/local/fresh/<station>-<UTC>-t2/last.txt`
- Backup on the station: `core-backups/<UTC>-fresh/`, beside the core's database folder

## 2. T2 on both stations

Once both stations are fresh, and before T3 (choice 6 runs it):

```
cd SAGA-CHECKOUT
python3 -I tools/fresh_station.py t2
```

- It changes nothing. Its exit code is T2's: 0 pass, 1 fail, 2 refused, 3 a driver error. It also fails when the 5066
  node addresses in the setup files are missing for a service that runs ARQ, or not all different.
- Log: `SAGA-CHECKOUT/local/fresh/both-<UTC>.log`. Summary: `SAGA-CHECKOUT/local/fresh/both-<UTC>-t2/last.txt`.

Choice 5 runs T2 on Gangleri, through its unit:

```
sudo systemctl start gale-roundtrip-preflight      # on Gangleri
cat /var/lib/gale-roundtrip/preflight.txt
```

[The harness guide](harness.md) lists what T2 checks ("Preconditions by tier").

## 3. DUMMY LOAD timing

The confirmation does not expire. It holds until the operator clears it (the clear step, typed `CLEAR`) or the antenna
setup changes ([gale-tx.md](gale-tx.md), "The dummy-load interlock"). gale-key holds Gangleri's. Har's is the 857Draws
unit's gate on its Pi, read through gale-rx ([station-controller.md](station-controller.md), "The dummy-load
interlock"). Choice 1 shows Har's as the core reads it. `--fresh` confirms it. Choice 6's steps that key refuse when
Har's is not confirmed or cannot be read.

## 4. T3 (Gangleri)

Choice 6 runs this after sections 1 and 2 and the front end step. By hand, with nothing updated first:

```
sudo systemctl start gale-roundtrip                # on Gangleri; it returns when the run ends
systemctl show -p Result -p ExecMainStatus gale-roundtrip
cat /var/lib/gale-roundtrip/last.txt
```

| Exit (ExecMainStatus) | Meaning |
|---|---|
| 0 | Pass |
| 1 | Fail |
| 2 | Refused |
| 3 | Driver error |

The menu ties the result to its own run: a unit start or a `last.txt` older than the run's start fails the step.

**Har's order to air.** gale-rx records the phase times of each send through the 857Draws unit, in
`status.last[].unit_times` (`tools/gale_rx.py`, `unit_times`; [station-controller.md](station-controller.md)): the
order, the end of the DUMMY LOAD attestation read-back, draws-send's start and end, and from the Pi's clock PTT asked
on, PTT on, the play start and PTT off, with the PTT lead set. An ALE answer frame has no read-back. T3 is the
measurement that reads them. They are times, not a gate.

## 4a. The ALE leg

`tools/ale_leg.py`, run by choice 6 after T3 and alone by choice 9. One station calls the other by 2G ALE, into the
dummy loads. The menu runs it with `--caller har --called gangleri --scanning`; `GALE_ALE_CALLER`, `GALE_ALE_CALLED`
and `GALE_ALE_SCANNING` change that. Below, Har calls and Gangleri scans.

The leg is a walk. Every act under test is a key on a station's kiosk, and every result is read from the screen's
text. The core's `steps`, `ale_calls` and `status`, and the station controllers' status, are read to confirm it. One
thing is asked of a controller directly: step 6c sets the test drop and clears it, and with `--arq-mode` the transmit
mode is set and cleared. Every call and address is masked.

- **1.** Each station's `ALE answers` line in SETTINGS. Where a kiosk shows none and the core's `steps` confirms that the
  ALE ANSWER row does not apply, the leg prints `not run: <station>: <the row's reason>` and exits 4.
- **2.** Gangleri's ALE ANSWER is granted in SETTINGS > STEPS, with the typed answer `ALE ANSWER`, then y. Where step 1 read
  ON, nothing is pressed. With `--reply-windows` Har's is granted too, for the reverse call.
- **2b.** Gangleri's controller, read only: its scan plan's automatic-control channels and the transceiver's park. Har calls
  on the next automatic-control channel after the park, in the plan's order and wrapping, so the cue must move the
  transceiver. A scanner that does not read `scan` fails here, and nothing is called.
- **3.** Har's kiosk places the call: SETTINGS > BOOK, Gangleri's row, `l`, the pick of channel, the question, y. BOOK's
  line is read until it is linked (pass) or failed (fail, with the screen's reason). The linked line shows where the
  reply started, beside Twr. It passes only when the start, less the late terms shown as measured, plus the most it
  can read early, is within Twr. A line with no start fails. A term that is not measured is never taken off.
- **4.** MAIN on both kiosks shows the link up (MIL-STD-188-141B A.5.5.3.4), confirmed by `ale_calls`, and Gangleri's BOOK
  shows the link and the answer's phases as `MEASURED` lines. The reply check and these reads share 15 seconds, half
  of Twa (30 s, Table A-XV), so that the message can go out before Twa ends the link. Past that they fail.
- **3t.** The message on the link. It runs after step 4's reads. Har sends one message from MSG-COMPOSE, Gangleri opens it
  and sends its receipt, and Har's MSG-OUTBOX shows the receipt.
- **5.** Har's BOOK `r`, y ends the link. A link that already ended on Twa (A.5.5.3.5.2) is a valid end and passes.
- **6.** MAIN on both kiosks shows the link ended (A.5.5.3.5), and `ale_calls` confirms it.
- **6b.** The link past the old bound. Har calls again. The two stations exchange a short message and its receipt, strictly
  in turn, for 130 s. Har's next message goes once the last receipt is in, the exchange is known lost, or 25 s after
  the message went out. `ale_calls` must still read the call linked at least 120 s after BOOK showed it. The leg
  waits up to 35 s for both 5066 nodes to release, then ends the link with `r`. A link that Twa ended first fails.
  A `MEASURED` line per station gives the longest gap on the air against Twa. Then no ARQ key may have started at
  either station after its own link's end.
- **6c.** A message by STANAG 5066 ARQ on the link. Both controllers' `status.arq` must show the node ready on the radio.
  Gangleri's test drop is set to `data3`, so that it drops the 3rd data frame after demodulation and before 5066.
  Har calls again and sends a message of at least 3 data frames. Gangleri shows the text whole and in order and
  sends its receipt. The node's confirm proves only the link transfer; the receipt proves delivery. After the end,
  from both controllers' `status.arq`: at least 3 data frames keyed, exactly one dropped (the 3rd), Har's node
  resent it, every data frame reached Gangleri's node, and the message and its receipt were both confirmed. The
  `MEASURED` lines give the CAS-1 set-up burst by burst, the turnarounds against the ACK wait, the resend's wait and
  the keys used. The no-key-after-the-end check of 6b runs again. The drop is cleared and read back whatever
  happened; a drop left set fails the leg.
- **7.** The end key on its own. Har calls once more and ends the link with `r` the moment BOOK shows it linked.

After that every check runs, whatever came before:

- **8a.** Gangleri's MAIN shows `Incoming`, the call heard on its scanner. It holds 60 s.
- **8b.** MAIN on both kiosks shows the end key's link ended.
- **8c.** Gangleri's `status.scan_cue` shows the cue followed on the picked channel, and its answer went out there. Two
  `MEASURED` lines give the cue's latency and the tune's finish against Tsc.
- **8d.** Each station's `status.ale.rx_level`: how far over its noise floor each ALE frame from the other station read. A
  frame under the busy threshold fails, because that station could key over the other's bursts (A.5.4.7).
- **8e.** Each station's PTT lead (below, "The PTT lead").

8a, 8c and 8d run only with `--scanning`. After the call, a failure stops none of the checks. Steps 1 to 2b come
before anything goes on the air, and end the leg at their first failure. `MEASURED` lines never change the exit code.

Choice 6 adds `--reply-windows` and `--sis-delivery`. `--reply-windows` checks the ALE reply timing from both
controllers, matches each data D_PDU to its ACK within the sending node's own ACK wait, and runs the ARQ exchange again
with Gangleri calling Har. `--sis-delivery` is "Choice 6 SIS delivery check". Set `T6_ARQ_MODE` (for example `600L`)
for choice 6, or pass `--arq-mode`, to fix the 5066 transmit mode; it must be one of `MODES` in `tools/appa_tx.py`.

| Exit | Meaning |
|---|---|
| 0 | Pass, or only link quality misses ("Choice 6: link quality, to test on air") |
| 1 | A check failed |
| 2 | Refused before anything was asked of a station |
| 4 | Not run: a station's ALE ANSWER row does not apply. The menu counts it as 0 only for the plain leg, choice 9 |

### The PTT lead

The lead is the time from PTT on to the start of the audio. Each keyer is set to one:

- Gangleri: gale-key's `PTT_SETTLE_S`, 50 ms (`tools/gale_key.py`). The player starts 50 ms after the PTT line reads
  back on. gale-key's reply gives `ptt_on` and `lead_set_ms`.
- Har: the Pi's `PTT_LEAD_MS`, 100 ms (the station map's key line for `/etc/draws-station/station.env`). The Pi's tx
  line gives `ptt_order`, `ptt_on`, `play_start` and `lead_ms`, the setting (`tools/radio_head.py`).

The controller puts each key's lead on `status.arq.tx` (ARQ) and `status.ale.key_leads` (ALE frames). The ALE leg reads
both (`tools/ale_leg.py`, `lead_checks`) and prints a `MEASURED` line per station: the number of keys, the least, the
median, the most and the setting. The leg fails a station when:

- its median is more than 8 ms off its setting, either way (`LEAD_TOLERANCE_MS`);
- its keys do not all report one setting; or
- no key told its lead.

The tolerance is one 141B tone period, Ttone (MIL-STD-188-141B Appendix A, Table A-XV): 8 ms at 125 tones a second. A
lead that is off by E moves every burst by E from where the station meant it, so E under one tone period keeps each
tone inside its own symbol period. It is the tightest of the budgets the lead eats into. Twr leaves about 400 ms from
the order to the audio on Har: 1306.7 ms, less 802 ms to the word phase and about 105 ms of receive chain
([station-controller.md](station-controller.md), "ALE on a radio head: the timing").

## 5. Reading the summary

- `last.txt`: read this first. The menu prints it after T3, and choice 7 shows it again.
- `last.json`: the same run in full, with its phases and their steps.
- `prev.json`: the run before.

[gale-web-walk.md](gale-web-walk.md) describes the fields.

## 6. On a red

| What | Do |
|---|---|
| `--fresh` 2, "a round trip is running" | Wait for it to end, then run the same command again |
| `--fresh` 2, a setup file named | Fix that file in the master folder on saga, then run again |
| `--fresh` 2, "mARScom pair" | The checkout or its core is not the published pair. Restore the pair, then run again |
| `--fresh` 2, a checkout "which is not behind" | That station's checkout holds a commit the deployed one does not. Move it by hand, then run again |
| `--fresh` 1, `FAILED step` | The log names the step and the backup. Nothing was undone or deleted. Fix the cause, then run again |
| `--fresh` 1, `RECORDS BREACH <path>` | Something else changed that file during the run. Nothing was undone or deleted, and T2 was not run. Read the path, then run again |
| Menu 2, `REFUSED: menu:` | The line names the cause. Fix it in `SAGA-CHECKOUT` and run the menu again |
| Menu 2 with no message | A variable the paired release refuses is set. Unset it |
| T2 `dummy` | Run `--fresh` on that station (section 3) |
| T3 1 or 3 | Read `last.txt`, then the core's journal on each station at that time (`journalctl -u appliance-core`) |
| Exit 5 | A harness fault: the test failed to do its part, not the station. The log lists it under `== harness faults` |

## Choice 6: the run in order

1. T0 and T1, before any station is touched. A pass on the same station tree and the same core is reused.
2. The station lock, then the refusals: an engineering take-over, a round trip running, or a failed pre-key check
   (`tools/prekey_check.py`, read only). Each is exit 2, with nothing changed.
3. Setup: the scan step's cleanup, `--fresh` Gangleri, `--fresh` Har, T2 on both stations, the front end. After each
   `--fresh` the station's WWV blocks are held off (`tools/wwv_hold.py`), so that no block interrupts the scan. A
   failed `--fresh` on Gangleri still lets Har's run. Any setup step that is not 0 stops the run before T3.
4. T3, then the ALE leg with the live reply windows and the SIS delivery check.
5. The station runs itself, EMCON, RLSU (`tools/rlsu_leg.py`), the ALE follow-on (`tools/follow_on_leg.py`) and the
   station voice step (`tools/voice_leg.py`).
6. The scan of the services, the word labels, the payload modes, the TX read, and the Group, AnyCall and AllCall calls
   (`tools/ale_leg.py --collective`).
7. gale-key's controller-only check, then the bench key and first on-air step.
8. LQA polling, then LQA by service.
9. Whatever happened: ALE answers off and the standing grants off on both stations, EMCON off on each station that the
   run released ("EMCON after a restart"), then WWV given back.

From T3 on, a red step does not end the run by itself. The menu records it and reads both stations
(`tools/station_read.py --in-run`). The run goes on when they are as the run left them, and stops when they are not. A
refusal (exit 2) stops the run, but for the follow-on step's address refusal. The word label step and LQA by service
are not run when the ALE leg did not pass, because they read its call.

| Exit | Meaning |
|---|---|
| 0 | Every step passed or was not run |
| 1 | A step failed, or an off step failed |
| 2 | Refused, and nothing failed |
| 5 | A harness fault, and nothing failed |

The off step for ALE answers sends `standing_off` through each core, then reads the ALE ANSWER row every quarter
second for up to five seconds (`tools/ale_off.py`). Any service still granted fails the step and the run.

The log ends with the link quality lines, the harness faults, and each step with its outcome.

### Choice 6 SIS delivery check

`--sis-delivery` checks what each kiosk claims about delivery, in both directions. A message sent with 5066 ARQ on the
live link must reach the far inbox whole, and both outboxes must show delivery confirmed for the message and its
receipt. After the link is down, a non-ARQ message must show Sent and never claim delivery. The leg requires each of
these checks by name (`tools/ale_leg.py`, `SIS_STEP_DELIVERED` and `SIS_STEP_SENT`), so a check the walk skips fails
the run.

## Choice 6: link quality, to test on air

A step on the air that misses because the far end could not decode what was sent prints one line and does not fail the
run:

```
LINK QUALITY (to test on air, #190): har to gangleri: <what missed>: <evidence>
```

The rule is one module, `tools/link_quality.py` in mARScom-link. A miss is link quality only with both of these, read
from the stations and never from the step's own failure:

1. **The sender keyed.** gale-key's last key timestamp rose, the controller recorded the payload keyed, the 857Draws
   unit logged a PTT on, or the peer confirmed the ARQ keys.
2. **The receiver had nothing decodable for it.** Its live decoder delivered fewer bursts than were sent, or, for an
   ALE call, its controller logged no called-side outcome. A 110D miss needs a matching WID and an attempt that ended
   in lost sync or with no EOM.

Anything else still fails: a sender that did not key, a refusal, a crash, a screen step failing, or a matching decode
with no core row. MELPe 2400 is the one exception. The voice step logs a no-decode of it either way under a known issue
(`tools/voice_leg.py`, `KNOWN_LINK_FAILS`).

The steps that use the rule are the ALE leg's calls and ARQ exchanges, RLSU, the follow-on, voice, the payload modes,
the station runs itself, LQA polling and LQA by service. The menu also takes such lines from T3's `last.txt`. It lists
them all, or none, under `== link quality, to test on air (#190)`.

## Choice 6: the station runs itself

Choice 6 runs `tools/standing_leg.py` after the ALE leg and before the EMCON step. Nobody acts at the far station. A
test message an earlier run left waiting is cancelled first. Then, for each direction, Gangleri to Har and back:

1. The far station's service table must list `machine` and `auto_qsl` in its `automatic_modes`, else exit 2.
2. The far kiosk's BBS-SETUP turns Machine mode on and Acknowledge to auto QSL, each with its own save and y. The
   kiosk's standing grants line and the core's status must show both.
3. The sender's link format to the far station is set to plain, because auto-QSL answers only plain traffic. The kiosk
   has no screen for it, so it goes through the core.
4. Both stations must be idle within 60 s. Then the sending kiosk sends from COMPOSE. The far core must hold the
   message and key its own QSL. The receipt must reach the sender's core, and its MSG-OUTBOX must show the message
   receipted.
5. Whatever happened, the grants go off, and the far station's settings and the sender's link format go back as they
   were. Each is read back. Anything not back fails the step.

Routing over a third station is not checked: two stations cannot show a relay. Exit 0 pass, 1 fail, 2 refused before
any grant, 3 driver error.

## EMCON after a restart

Each start of the core is in EMCON (radio silence). No setting skips this. So a step that restarts a core, or a run
whose fresh setup did, proves the rule before it transmits (`tools/emcon_start.py`):

1. `status.emcon` must read true and `status.emcon_cause` must read `restart`. No standing grant may be on.
2. gale-key's last key must be older than the start of the core. In 10 s nothing may be sent, and no waiting message
   may go. Har has no gale-key, so its proof is the core's own counts.
3. F11 on the station's screen must ask, and EMCON must still be on. The log names the count and the modes. After y,
   `status.emcon` must read false.

Choice 6, choice 9, the matrix, the call phase of e19 and the named steps do this once, before their first step that
transmits. The scan services step, the LQA by service step and the follow-on step do it after their own restarts. A
station that is not in EMCON although its core started during the run is a FAIL. An EMCON that a person turned on is
refused: a test does not release it.

At the end of a run, ALE answers and the grants go off first. Then EMCON goes off only on a station that the run
released. Choices 2, 3 and 4 leave each station in EMCON. An engineering take-over (e1 to e19) starts the core again at
its end, so the station is then in EMCON. A take-over is refused with EMCON on: release it first with F11 and y.

## Choice 6: EMCON revokes every grant

Choice 6 runs `tools/emcon_leg.py` after the station-runs-itself step and before RLSU. Nothing keys. It gives its own
grants, because the step before put its grants back off. On each station in turn, Gangleri then Har:

1. EMCON must read off, and the station must be idle within 60 s, so that no grant made here keys anything. The modes
   are the service table's `automatic_modes`. A radio head never grants routing, and the step names it as not granted.
2. The kiosk grants each mode with its own y: machine mode and auto-QSL in BBS-SETUP, routing in BBS-ROUTES (`o`), ALE
   answers in SETTINGS > STEPS > ALE ANSWER. Each must be held in the core, at the station controller and, where
   fitted, at gale-key.
3. F11 on the station's kiosk. Within 30 s no grant may be left in any of them. SETTINGS must read radio silence ON
   and ALE answers off, and BBS-SETUP's standing grants line must read none. A `MEASURED` line gives the time. The
   core must refuse to prepare an ALE call because of EMCON, with gale-key idle and its last key timestamp unchanged.
4. F11 again must ask before it turns EMCON off. After y, `status.emcon` must read false and every grant must still be
   off. Then SETTINGS `e`, y turns EMCON on once and off once.
5. Whatever happened, EMCON goes off, every mode goes off, and the settings go back as step 1 read them. Anything not
   back fails the step.

Exit 0 pass, 1 fail, 2 refused before anything was asked, 3 driver error.

## Choice 6: services leave and rejoin the scan

Choice 6 runs `tools/scan_services_leg.py` after the voice step. Nothing keys. On each station in turn:

1. The station controller's `scan_status`, read only. A station with no scanner is not run, and the step says so. The
   step keeps the plan, the services scanned and each one's channel count.
2. The service to move is a scanned service other than the run's, where there is one. With two or more services worked,
   it goes off and then on. With only one worked, another that the tables allow goes on and then off. With no other
   table, a test service is brought in (below).
3. Off, from the kiosk (SETTINGS, `s`). The scanner must no longer name the service or count its channels, and must
   still scan every other service.
4. On again. The scanner must name the service with as many channels as before, on the plan it ran before.
5. Whatever happened, the services worked go back, and the scanner must run the plan of step 1.

No station checked fails the step. Exit 0 pass, 1 fail, 2 refused, 3 driver error, 5 harness fault.

### The test service

A station that works one service, with no other table, gets a test service for the check and loses it again before the
next station is run (`tools/test_service.py`).

- **Which one.** The first of the fixtures in `tests/fixtures/test-services` that the station has no table of.
- **Receive and scan only.** `transmit` is false, with no automatic mode, no Step 0, no identity file and no park
  channel. Its plan and data are under `local/scan-services-test` in the station's checkout.
- **The snapshot.** Before the install, the station records the sha256 of every file in its service tables, channel
  tables and scan folder. The step's folder is also the marker a later run finds.
- **The install.** The table and its channel table are installed root:root 0644, and must pass the station's loader and
  the core's `--check-services`. Then gale-rx and the core are restarted, within 60 s. The scanner is not: turning the
  service on at the kiosk must bring it into the scan, and that is part of the check.
- **The removal**, whatever happened. The service is turned off, and only what the install put in place is taken out.
  Every file is compared with the snapshot. Only when all match is the folder removed.
- **A killed run.** TERM, HUP and INT end the step through the removal. After a run killed outright, choice 6's setup
  takes the service out first (`tools/scan_services_leg.py --cleanup`). A failure there stops the run.

## Choice 6: LQA polling

Choice 6 runs `tools/ale_leg.py --lqa` before LQA by service, into the dummy loads (MIL-STD-188-141B A.5.6.3.4, the
individual LQA poll, and A.5.4.5, the channel chosen by LQA). Har is the caller, and Gangleri scans.

1. A station whose core does not advertise polling and choice by LQA gets `ale-lqa-poll = yes` and
   `ale-lqa-max-age-s = 3600` in its `gale-rx.conf`, and gale-rx is restarted. The lines the file held before are saved
   beside it and put back at the end.
2. ALE ANSWER is granted on Gangleri from its kiosk, as the ALE leg grants it.
3. Har's BOOK, `l`, polls every automatic-control channel in plan order. BOOK's line must show the measurement both
   ways, equal to what Har's controller stored. Gangleri's controller must hold Har on that channel, measured both
   ways.
4. Har's BOOK, `l`, the pick's best channel by LQA. The question must name the stored best, the call must link on it,
   and `r` ends it.

When no poll is answered, the step logs link quality and makes no ranked call. The payload step
uses one poll, not the whole sweep.

Set `GALE_LQA_REUSE_S` to a number of seconds to reuse a stored ranking when both stations hold two-way measurements
that young on every automatic-control channel. It must be positive and no greater than either station's
`ale-lqa-max-age-s`, else the step refuses (exit 2). Left unset, the step always polls.

Exit 0 pass, 1 fail, 2 refused, 4 not run (no ALE link control there; the menu counts it as 0), 5 harness fault. No
address or frequency is printed.

## Choice 6: LQA by service

Choice 6 runs `tools/lqa_service_leg.py` last. It first takes out a test service an earlier run left. Then, on each
station whose core reads LQA for two or more services:

1. Each service's `heard_stations` must say that service, and hold no row of another.
2. Every row of the read with no service must be in its own service's read, heard at the same time. A row of a service
   with no table now is history and is only counted, unless it was heard within 3 hours: that
   fails.
3. No station may be heard at the same moment in two services.
4. The far station must be heard in the run's service, and in no other.

A station that works one service has nothing to keep apart. On Gangleri the step makes the second service itself:

1. Read only: the scanner scanning, the services worked, and the channel Har calls on, picked as the ALE leg picks it.
2. A test service (above) whose name sorts before the run's is installed. It holds channels of the run's own channel
   table, taken at run time, and never the call's channel or the park.
3. It is turned on from the kiosk where the core did not turn it on. The scanner must name it with those channels.
4. ALE ANSWER is granted on Gangleri. Har keys one ALE call in the run's service and ends it the moment BOOK shows it
   linked. The test service keys nothing.
5. Gangleri's core must read Har in the run's service within 60 s. Then checks 1 to 4 run on the two services.
6. Whatever happened, the services and ALE answers go back, the test service is taken out, and the station's files must
   match the snapshot.

Har, when it works one service too, is not run and the step says so. No station checked fails the step. Exit 0 pass,
1 fail, 2 refused, 3 driver error, 5 harness fault.

## Choice 6: the radio front end

Choice 6 runs `tools/frontend_leg.py` after T2 on both stations and before T3. On each station gale-rx reads the
radio's EEPROM and writes, with the BC command only, the pairs whose front-end bits differ. It keeps the neighbour byte
and reads each written pair again. The setting is the same on both radios: IPO, ATT and NB off, AGC on
(`tools/frontend_set.py`, `FRONT_END`). A radio that is right is not written. It keys and tunes nothing, and its report
never names a dial.

Exit 0 pass, 1 fail (a pair still differs after its write), 2 refused (a read failed, the radio is in memory mode or
keyed, or gale-rx did not answer; nothing was written), 3 driver error.

## Choice 6: word rows carry the channel label

Choice 6 runs `tools/word_label_leg.py` after the scan step, read only, and only when the ALE leg passed. On each
station it reads the ALE word rows received since the scanner first ran the build it runs now, and since
this run began touching the stations. Each row must carry `label`, and the label must be in its service's channel table.
A station with no row in that time fails the step. The report gives counts, services, engines and labels, and never a
dial. Exit 0 pass, 1 fail, 3 driver error.

## Choice 6: payload modes on the air

Choice 6 runs `tools/payload_modes_leg.py` after the word label step. It keys payload modes between the two stations,
Gangleri to Har and then back, into the dummy loads:

1. The service is the one each station's tables opt in for Step 0 (`keying.step0_bench`). The step is refused, exit 2,
   when a station opts in none or more than one, when the two differ, or when a table or a core lists no payload mode
   for it.
2. Both stations must be idle. One LQA poll picks the channel, and both transceivers are parked on it.
3. For each mode, the sender's COMPOSE takes the PLAIN template, the far address, a short body with the run's tag, and
   the mode. The y question must name the mode. The far core must then hold the decode: the sha256 and byte count of
   the body sent, received in that waveform and mode. Every byte is checked against the bytes sent.
4. After a decode failure or a link quality miss, the step cleans up, polls again and goes on with the next mode. A
   harness fault or a refusal stops the set.
5. Whatever happened, both kiosks go home, and a message of this walk still waiting on the sender is cancelled.

The default order is `600S,75S,75L,1200S`. Set `T6_PAYLOAD_MODES=600L,300L` for choice 6, or pass `--modes`, to choose
others. Each must be in the Step 0 service's table, or the run is refused before setup. Exit 0 pass, 1 fail, 2 refused,
3 driver error, 5 harness fault.

`scripts/test-menu.sh mode-matrix` runs the selected payload modes and 5066 directions one at a time, with choice 6's
setup through T3 and its end. `T6_MATRIX_PAYLOAD` and `T6_MATRIX_ARQ` give the lists, and `none` skips a group. An
invalid entry is refused with exit 2 before setup. The exit code keeps the first failure.
[The harness guide](harness.md) describes the picker, the soak and `T6_MATRIX_NO_SETUP`.

## Choice 6: the radio's TX state and meters on receive

Choice 6 runs `tools/tx_read_leg.py` after the payload modes. Nothing keys. On each station one `tx_read` goes to
gale-rx's control socket, which reads opcodes 10, F7 and BD of an FT-857 or FT-897, read only. A station with no
control socket, or a radio that offers no TX read (a radio head), is not run. F7 must answer one byte that reads not
transmitting, BD must answer one byte, and opcode 10 must be silent or read 00. gale-key must read not keyed. A keyed
station is waited for first. At least one station must be read. Exit 0 pass, 1 fail, 3 driver error.

## Choice 6: gale-key takes orders from the controller only

Choice 6 runs `tools/key_order_leg.py` after the collective calls. Nothing keys. gale-key takes a prepare, key, grant or
step only from a peer in the station controller's systemd unit (`tools/gale_key.py`). On each station, over ssh, from a
user session that is not in that unit:

1. gale-key's status, read only. A station with no gale-key socket is not run. gale-key must read ok, not keyed, its
   PTT lines low, and the controller's control group resolved. With none resolved it refuses every order, so a refusal
   would prove nothing.
2. A key order and a prepare, each sent once. Neither names a WAV, a channel or a token. Each must be refused, not
   keyed, with gale-key's own reason for an order that is not the controller's.
3. gale-key's status again: not keyed, the PTT lines low, and the last key timestamp unchanged.

No station with gale-key fails the step. Exit 0 pass, 1 fail, 3 a station that cannot be read.

## Choice 6: the bench key and the first on-air step

Choice 6 runs `tools/air_steps_leg.py` after the controller-only step. On each station, through the core's
`step_prepare` and `step_confirm`:

1. The core's steps, read only. A radio head is not run, because the bench row does not apply there. The service is the
   one that opts in for Step 0. None, or two, is refused before anything keys.
2. The bench key, then the PTT line (`tools/bench_steps.py both`). DUMMY LOAD must be confirmed, and gale-key idle with
   its interlock holding. The bench key is a 1000 Hz audio tone for 5 s, ended with PTT off sent. The PTT line step is
   answered on that key, typed `IT KEYED`. Both rows must read done.
3. The first on-air step. It is made once on a station: gale-key refuses it again once its `ON_AIR_ENABLED` marker is
   written.
   - Recorded: its prepare must be refused as recorded already, nothing may key, and the row must still read done. The
     marker is never cleared.
   - Not recorded: the step is walked, with the typed answer `ON AIR`. It is one 5 s key into the dummy load, and the
     row must read done.

No station where the steps apply fails the step. Exit 0 pass, 1 fail, 2 refused before anything keyed, 3 driver error.

## Engineering choice e19: the JITC ALE scan test

Command, on saga: `scripts/test-menu.sh e19 gangleri`, or `scripts/test-menu.sh e19 gangleri --with-call har`.
It is not a part of choice 6. The code is `tools/jitc_scan.py` (rate) and
`tools/jitc_call.py` (call).

**The scan rate phase** runs inside the engineering take-over. It only receives. It never keys.

1. It makes a list of ten channels at run time: first the channels of the current scan set, then those of the other
   receive tables of the station. The list and its plan stay in the job's scratch and are removed. Each channel has
   its own tuning window, so each visit retunes the receiver.
2. It runs `build/ale-scan` on the SDR input of the station for 100 scans at 2 channels per second, then 100 scans at
   5 channels per second. The nominal time is 12 minutes.
3. For each rate it gives a line for "each channel visited in plan order" and a line for "each dwell at least Td".
   It reports the measured scan rate, the time of one scan from the wall clock and from the sum of the dwells that
   the scanner reports, and the time of each visit.

**The call phase** (only with `--with-call har`) runs after the take-over ends, with both stations in normal operation.
It keys both stations into their dummy loads. Har calls from its kiosk, as choice 9 does. The scanner of Gangleri
scans its usual channels, not the ten-channel list. There are two calls:

1. The first call: the scanner must hold the channel. The end key ends the link. The scanner must scan again.
2. The second call: no traffic. The link must end on Twa. The scanner must scan again.

At the end, ALE answers, EMCON and standing grants are off on both stations.

| Line | Limit | Source (MIL-STD-188-141B) |
|---|---|---|
| Dwell | at least 500 ms at 2 channels/s, 200 ms at 5 | Table A-XV, Td |
| Scan rate and time of one scan | 2 and 5 channels/s; no tolerance: report only, no verdict | A.4.2.1; JITC 141B procedure, table C-28.1 steps 17 and 18 |
| Stop on a call | the scanner holds the channel | A.5.5.3.2 |
| Resume after the end key | the station returns to the available state; no time given | A.5.5.3.5, A.5.5.3.5.1 |
| Resume after the time limit | the link ends after Twa, 30 s; no tolerance | A.5.5.3.5.2, Table A-XV |

The test watches 60 s for the scanner to scan again. This is the time of the test, not a limit of the standard.

Each line is PASS, FAIL or NOT MEASURED. The exit status is 0 (all lines pass), 1 (a line fails) or 2 (a line is not
measured). The report is on saga in `local/jitc-scan/<UTC>/report.txt`. It has no frequency and no station call.

What e19 does not measure:

- It does not measure RF. It does not show that the receiver hears a signal inside the dwell (linking probability,
  A.4.2.3, and the 14 s link time of the JITC link establishment test).
- It does not measure the retune apart from the visit time.
- The stop on a call is on the usual scan set, not on ten channels.
