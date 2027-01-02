# The amateur world: HFN scanning beside MARS

Design section 7 names the station's worlds and fixes the amateur default. This page covers
the scanner's side of it: the HFN plan, the world setting, what the scanner emits, where
amateur data lands, the identity and listen-only, and the key rule. The kiosk side (the
startup prompt, the world switch and the trim offer) belongs to the terminal coordinator.
This page gives the exact interface for it.

Every world receives only. Nothing here transmits, sounds or changes the gale-tx/WAV pin.

## Why the HFLink scan stopped

On 2026-11-21 ale-scan ran `auto_all.plan`, the 21-channel AUTO.QRG set, which held 8 of
the 9 HFN channels. The same day it moved to `j0g_scan.plan`, an 11-channel MARS
checkerboard set with no HFN channel. From 2026-11-23 it has run the schedule
`j0g_schedule.txt`, whose free (scan) slots run `j0g_scan.plan`. No plan in
`local/net_plans` carries an amateur channel. These findings come from Gangleri's launcher
logs and plans, read as counts and plan names only.

## Worlds

| World | Receives | Plan | Data |
|---|---|---|---|
| `mars` | MARS only, exactly as before | a MARS plan or `.txt` schedule | MARS store dirs |
| `amateur` | the amateur set only | an amateur plan (`plans/amateur/hfn`) | `.../<terminal>/amateur/...` |
| `both` | MARS, plus the amateur set in every scan | MARS plan or schedule, with the amateur set merged into its scan plans | each word and capture to its own channel's world: MARS dirs or `amateur/...` |

`scripts/lib_world.sh` picks the world. The first of these that applies wins:

1. The first word of `~/greybeard-ale/local/world`. This is the operator's setting: the
   core's `settings_set world` writes `GALE-DIR/world`, a temp file renamed over it
   (appliance-core `docs/api.md`, settings_set).
2. `GALE_WORLD`, the install's default, set in the units.
3. `both` on a station that has `local/net_plans/`: a MARS station defaults to both (design
   v1.9). The core's api.md gives `mars` here, which is the core's to align.
4. Otherwise `amateur`, the first-boot default with no settings USB: no prompt, listening
   only until a call is set.

**GALE-DIR on Gangleri.** api.md gives `gale-dir` a default of `.`, the core's own directory.
On Gangleri the core runs from `~/greybeard-ale/local`, and
`~/greybeard-ale/local/appliance.conf` sets no `gale-dir`. So `GALE-DIR/world` is
`~/greybeard-ale/local/world`, the file `lib_world.sh` reads. The terminal image runs its core
in `/var/lib/gale/local`, and the image's own launchers are not covered here.

### World changes

User unit `ale-world.path` (`PathChanged=%h/greybeard-ale/local/world`) starts
`ale-world-restart.service` (`scripts/ale_world_restart.sh`). That script logs one line,
then, for the units that are enabled:

1. stops the scanner;
2. restarts the engine;
3. starts the scanner.

The install writes both units and enables the path unit last.

**Checked against the services change** (roadmap greybeard-ale #18, stage 1, item 7,
2026-11-27). The unit is neither stale nor obsolete:

- The scanner's launchers (`ale_scan_gangleri.sh`, `ale_engine_station.sh`,
  `ale_catchup_station.sh`) still take what they receive from `local/world`, through
  `scripts/lib_world.sh`. None of them reads a service table.
- The core's `settings_set world` still writes that file. Only `tx-world` retired.
- The service tables at `/etc/greybeard-ale/services/` change only when the installer writes
  them, and the installer restarts their readers itself (`docs/services.md`).

Stage 2 has the scanner read `worked` and `receive.scan_plan` from the tables. The unit then
retires, or is pointed at what the scanner reads, in that same change.
`tests/test_amateur_world.py` (`test_world_path_unit_watches_what_the_scanner_reads_after_services`)
fails when a launcher first reads the tables.

A world change is a restart of `ale-engine` and `ale-scan`. The control socket refuses a
plan of another world: `plan NAME` answers "a world change needs a restart".

In `both`:

- A plain plan, and every free (`scan`) slot of a schedule, is merged with
  `GALE_AMATEUR_PLAN` (default `plans/amateur/hfn`) by `tools/merge_plan.py`. The result
  goes to `local/merged/<plan name>` (mode 0600, CUI).
- Net slots run their MARS plan alone. WWV sync and net recording are unchanged.
- A merge that fails runs MARS alone and logs one line.
- Each window holds one world only: `merge_plan.py` packs MARS's channels and the amateur
  ones apart, and ale-scan refuses a both plan with a mixed window. MARS windows keep the
  overflow engine (munin) and the spool exactly as before. An amateur window never goes to
  either: it goes to the station engine, or is decoded in ale-scan while that engine is
  down or behind. Nothing amateur reaches munin or MARS's spool.
- The cost is cycle time. On Gangleri's own schedule (`j0g_schedule.txt`, whose scan slots
  run `j0g_scan.plan`), MARS alone is 2 windows (4 s), mixed packing would be 4 windows
  (8 s), and per-world packing is 6 windows (12 s). For the plans in gale-rx's
  `net_schedule.txt`, per-world packing gives 14 s (net02, 04, 08, 15) and 16 s (net06), so
  only net06 runs over 15 s. The trim does not shorten these: dropping 01B empties no
  window.

## No route between the worlds (design v1.9)

Nothing forwards, gateways or copies anything from one world to the other. Each output path
the scanner writes is held to that, and tested in `tests/test_amateur_world.py`:

| Output | How it stays in its world | Tested by |
|---|---|---|
| words | each word carries its channel's `world`; `daylog.py --world` writes amateur words only to the amateur log | `DayLog`, `Worlds.test_both_plain_plan_merged_and_words_split`, `Scanner.test_merged_replay_words_by_world` |
| captures and their sidecars and verdicts | `ale-engine --amateur-plan` puts each capture in its channel's world's dir; amateur captures are never marked for the overflow engine; the mars world refuses an amateur or both plan | `Scanner.test_engine_captures_by_world` (no amateur file in the core-watched dir), `Worlds.test_core_watched_captures_never_amateur_in_any_world`, `Worlds.test_engine_both_routes_captures_by_world`, `Worlds.test_engine_amateur_captures`, `Worlds.test_mars_world_refuses_amateur_and_both_plans` |
| visits (overflow engine, spool) | one world per window; an amateur window never goes to the overflow engine or the spool | `Scanner.test_amateur_window_never_goes_to_the_overflow_engine`, `Scanner.test_mixed_window_refused`, `Merge.test_merged` |
| LQA | every row tagged with its world; every reader asks for one world | `Lqa` |
| fallback and catch-up | per world: `local/amateur/fallback/` into `amateur/`, under amateur locks | `Worlds.test_catchup_both_each_world_to_its_own`, `Worlds.test_catchup_amateur` |
| status | `world` and `channel_worlds` per channel; a plan of another world is refused | `Scanner.test_control_identity_and_status` |
| scan log, WWV, RSP2 trace | the amateur world's own dirs; in both, the run's (MARS's) | `Worlds.test_amateur_touches_nothing_of_mars` |
| identity and keys | amateur only: `local/amateur/own_address.txt` and `plans/amateur/keys/` | `Worlds.test_amateur_refusals` |

Cues and RX events are not made by the scanner. Tyr handles their side.

## The HFN plan

- **Source:** `plans/amateur/hflink-2019-hfn.txt`, the HFLINK Worldwide Channel Matrix 2019,
  version V2019MAY09D, effective 15 July 2019, from https://hflink.com/channels/ (fetched
  2026-11-26). It holds the rows that carry HFN, with every column of each.
- **Checked against:** openALE's `nets/USA.ale`, `NET:HFN 01B,03D,07D,10D,14B,18A,21B,24B,28B`:
  the same nine channels.
- **Builder:** the plans are made by `tools/qrg_plan.py --hflink`, which is the smallest
  reader added to qrg_plan. HFLINK's PC-ALE `.qrg` was not used: `*.qrg` is git-ignored as
  CUI, and the matrix rows are the list itself.

  ```
  python3 -I tools/qrg_plan.py --hflink plans/amateur/hflink-2019-hfn.txt --net HFN \
      --service-table plans/services/amateur.json --scan-rate 2 \
      --wwv-khz auto --wwv-every-min 240 --wwv-mins 25 -o plans/amateur/hfn
  python3 -I tools/qrg_plan.py --hflink plans/amateur/hflink-2019-hfn.txt --net HFN --auto-only \
      --service-table plans/services/amateur.json --scan-rate 2 \
      --wwv-khz auto --wwv-every-min 240 --wwv-mins 25 -o plans/amateur/hfn-auto
  ```

  The RTL-SDR plan (`ale-scan --source rtlsdr`, a receive-only station such as a Pi with a
  dongle) is the same list at a rate the dongle runs and its WWV blocks divide (2 MS/s, a
  whole multiple of 500 kS/s), packed into a 1600 kHz span:

  ```
  python3 -I tools/qrg_plan.py --hflink plans/amateur/hflink-2019-hfn.txt --net HFN \
      --service-table plans/services/amateur.json --rate 2000000 --bw-khz 1600 \
      --scan-rate 2 --wwv-khz auto --wwv-every-min 240 --wwv-mins 25 -o plans/amateur/hfn-rtlsdr
  ```

  It holds the 9 channels in 9 windows, one each, with a 0.5 s dwell for a 4.5 s cycle.
  ale-scan refuses the 8 MS/s plans on an RTL-SDR, and checks this one before it opens
  the dongle.
- **What the plans hold:**
  - `hfn` has 9 channels in 4 windows, with a 1.125 s dwell for a 4.5 s cycle.
  - `hfn-auto` has 8 channels (no 01B) in 4 windows, with a 1.0 s dwell for a 4.0 s cycle.
  - Both use the MARS plans' 8 MS/s and 7 MHz. Each dwell comes from `--scan-rate 2`
    (2 channels per second, MIL-STD-188-141B A.4.2.1): one cycle lasts the channel count
    divided by 2, and each plan carries a `scan_rate 2` line.
  - The files have no extension, so ale-scan's status names the plan `hfn`.
- **The source and the three plans (hfn, hfn-auto, hfn-rtlsdr) are in git.** This is a deliberate exception to qrg_plan's
  "keep plans out of git", because the list is public. No MARS channel ever goes in
  `plans/amateur/`.

Plan keys added for worlds, which ale-scan reads:

```
world mars|amateur|both              the plan's world (default mars)
chan DIAL_HZ LABEL WORLD [plus] [auto]
```

- **`LABEL`** is HFLINK's label (`07DALE`). Screens show the label, never the frequency.
- **`plus`** is HFLINK's own NET+ mark ("important to scan in your area").
- **`auto`** means the channel's whole 3 kHz USB passband lies in a segment where US rules
  allow automatic control of a data station on HF (47 CFR 97.221(b)). HFLINK's matrix marks
  no channel for automatic control, so this flag comes from the service's table: its
  `radio.auto_segments_hz` (`--service-table`; docs/services.md). 01B on 160 m has no such segment.
- **The service** (Network management, 2026-11-29): `--hflink` needs `--service-table FILE`, the
  service's own table, read by the loader's rules. The plan's `service S` line and each `chan`
  line's service are its name, and no service's name or rule is in `tools/qrg_plan.py`.

## What the scanner emits

**Words.** Every word line ale-scan prints starts with `"world":"mars"` or
`"world":"amateur"`. The world is taken from the word's channel (its `chan` line), or else
from the plan's world, with MARS for a merged plan's unlabelled channels.
`tools/daylog.py --world amateur PREFIX` sends amateur words to their own day log, so no
amateur word lands in a MARS file and no MARS word in an amateur one. These words are what the
core's `word_feed {world}` reads; its rows, `incoming` and `last_word` carry each word's own
`world`. The amateur day files are `GALE_AMATEUR_WORDS/words-YYYYMMDD.jsonl`, by default
`local/amateur/words-...`, which matches the core's `amateur-words` default
(`GALE-DIR/amateur/words`, a prefix). On Gangleri the core's `amateur-words` must name the
store's `.../gangleri/amateur/words/words`, as its `words` names MARS's. Cues and RX events
are not made by the scanner; Tyr handles their world tag.

**Status.** These are the control socket's `status` fields, at the same socket path with the
same protocol. No status field carries a frequency: `channels_khz` and `hold.record_khz` are
gone, per appliance-core `docs/api.md` scanner_status. The core reads an older scanner's
`channels_khz` for one more release itself.

| Field | Meaning |
|---|---|
| `plan` | the plan file's name: `hfn` in the amateur world |
| `world` | `mars`, `amateur` or `both` (the plan in use; a net slot in `both` shows `mars`) |
| `channels` | the window's channels by name, in window order: the label, else the place `W<window>C<channel>` (1-based), as the core names them |
| `channel_labels` | their labels in window order; `null` for a channel with none |
| `channel_count` | how many channels the window in hand has |
| `channel_worlds` | their worlds in window order |
| `cycle_s` | one full pass over the plan's windows, seconds (windows x dwell) |
| `cycle_long` | `cycle_s` is over 15 s |
| `service_channels` | Data link: per service, `{"<service>": N}`, keyed by the service names of the plan (the tables'), each service's channels in the plan; every service of the plan has a key |
| `service_auto_channels` | the same keys: of those channels, the ones marked `auto` |
| `trimmable_channels`, `trimmable_auto_channels` | the sums of those two over the services a `trimmable` line names. `amateur_channels` and `amateur_auto_channels` are gone: nothing read them |
| `trim_available` | `cycle_long`, and there are amateur channels a trim to the `auto` ones would drop |
| `trim_channels` | the labels the trim keeps (the amateur `auto` channels) |
| `trim_active` | the trim is on (`trim on`), kept across restarts |
| `hold.record_channel` | the recorded channel's index in its window (1-based) |
| `own` | the identity: the call(s) read from the identity file (only with `--own`) |
| `listen_only` | `true` when no call is set |
| `own_error` | `null`, or what was wrong with the identity file |

**The trim.** When the kiosk sees `trim_available`, it may offer the trim. The control
socket command is `trim on|off`:

- `trim on` scans only the amateur channels marked `auto`. Every other amateur channel
  leaves its window, and a window left empty goes. MARS channels, `record`/`voice` lines,
  net slots and the windows' tuning are untouched.
- `trim off` restores the full set.
- The reply is `{"ok":true,"trim_active":BOOL,"windows":N,"channels":N}`. Status shows
  `trim_active`, and the change applies at the next visit boundary (`plan_pending` until
  then).
- The setting is kept in `~/greybeard-ale/local/amateur/trim` (`on` or `off`; the launcher
  gives ale-scan `--trim-file` in the amateur and both worlds). A restart and every
  schedule slot's run keep it.
- In the mars world there is no trim file, and `trim` is refused.
- With today's HFN list the trim drops only 01B.

`GALE_AMATEUR_SET=auto`, an install-time setting, instead merges only the `auto` channels
in the first place.

**During a world change** the core sees the following on the socket:

1. The socket goes away while `ale-scan` restarts (about 30 s with the RSP2 start).
2. It comes back with the new `world` and `plan`.

A dead socket during that gap is a restart, not a fault.

## Store

Amateur data lives under `greybeard-ale/<terminal>/amateur/`, beside the MARS folders. On
Gangleri that is `/srv/greybeard-store/greybeard-ale/gangleri/amateur/`, with these dirs:

- `words`
- `scan-log`
- `rsp2-trace`
- `wwv`
- `captures`
- `spool`

These rules apply:

- **Store-first, with the same guards per world.** The same store-loss guard and catch-up
  apply to the amateur world. Its fallback is `local/amateur/fallback/`, its catch-up locks
  are under `local/amateur/`, and a store failure marker is shared, because the store is one
  device.
- **The amateur world reads none of MARS's settings.** It reads only the `GALE_AMATEUR_*`
  settings. The launcher refuses any amateur output that is neither under `local/amateur/`
  nor under a directory named `amateur`, and refuses a plan outside `plans/amateur/` or
  `local/amateur/`. It never sets an overflow engine (nothing runs on munin).
- **The station engine follows the world.** In the amateur world it writes every capture
  to `GALE_AMATEUR_CAPTURES`. In `both` it routes each capture by its channel's world:
  `ale-engine --amateur-plan GALE_AMATEUR_PLAN --amateur-captures GALE_AMATEUR_CAPTURES
  --amateur-captures-fallback local/amateur/fallback/captures`. Amateur captures,
  sidecars and verdicts go only there, and MARS's go to `GALE_CAPTURES` as before. The
  catch-up moves each world's fallback into its own dir.

## LQA by world

`tools/lqa_db.py` tags every row of `words`, `transmissions` and `lqa_reports` with its
world, and the `lqa` view groups by world.

- **Where the tag comes from.** It is the word's `world`. A word logged before worlds has
  none, so it counts as amateur on a public HFN dial (`plans/amateur/hflink-2019-hfn.txt`)
  and mars otherwise.
- **Every reader in this repo reads one world only:**
  - `lqa_db.py --report --world mars|amateur` (default mars);
  - gale-term's LQA panel (`--lqa-world`, default mars). A database not yet migrated is read
    as "no data", never as both;
  - `proofs_onair.py`, which counts MARS rows only;
  - `soft_onair_judge.py` (`--world`, default mars).
  - `ale_health.py` reads no LQA.
- **Migration.** `lqa_db.py --migrate-world` tags the rows that have no world yet, by the
  rule above, and prints counts. It is idempotent: a second run tags nothing. The install
  runs it on the store's and local LQA databases, with ale-lqa stopped. `--merge-from`
  tags a pre-world source's rows as it copies them, which covers munin's database when
  `migrate_munin_records.sh` merges it.
- **Munin's database.** On 2026-11-26 the only LQA database is munin's
  `~/greybeard-ale/local/lqa.sqlite`, from the auto_all period; Gangleri has none yet. The
  migration would tag:
  - words: 547 amateur, 1823 mars;
  - transmissions: 40 amateur, 184 mars;
  - lqa_reports: 13 amateur, 39 mars.
- **Readers outside this repo.** The core's `heard_stations` (gale-web's HEARD and LQA
  panel read it through the core) and any channel choice the core makes from LQA are
  duet's. They must filter `world = ?` the same way.
- **Amateur LQA.** ale-lqa follows MARS's word log only, so amateur words are not ingested
  yet.

## Identity and listen only

The identity is **`~/greybeard-ale/local/amateur/own_address.txt`**, on the station only and
never in the repo. `GALE_OWN` overrides the path, which may not be MARS's
`local/own_address.txt`.

The file format is gale-term's: one address per line, where an address is 1-15 of
`A-Z 0-9 @` (case-folded). `#` starts a comment, and anything after the address on a line
is ignored. The tests and docs use the placeholder `N0CALL`.

| File | Identity |
|---|---|
| has an address | `own` lists it, `listen_only` is false |
| empty, comments only, missing or unreadable | no call: `listen_only` is true |
| has a line that is not an address | `listen_only` is true unless another line has a valid address; `own_error` says what was wrong |

The identity is re-read at these times, without a restart:

- at ale-scan's start;
- on `reload-identity` on the control socket (the reply carries `own`, `listen_only` and
  `own_error`);
- on SIGHUP to ale-scan, which with `--own` reloads instead of stopping;
- on `systemctl --user reload ale-scan`, which sends `reload-identity`.

**For the kiosk prompt:**

1. Write the call to the file. Write a temp file and rename it over the identity file.
2. Send `reload-identity` on the control socket. `systemctl --user reload ale-scan` does the same.

Until the station has asked, the seeded file stands: the install seeds the call it is given
with `--own-call`, and never overwrites an existing file. A station with no settings has no
file, so it listens only.

## Keys

The scanner and the core read no key at all. There is no ALE LP or AMD key path in
ale-scan, ale-engine or the launcher.

The amateur world's one key setting is `GALE_AMATEUR_KEY`. It defaults to the public
default `plans/amateur/keys/public-default`, which is published here and means "no linking
protection, no encryption": US amateur rules forbid messages encoded to obscure their
meaning (47 CFR 97.113(a)(4)). The launcher refuses an amateur or both run whose key path
resolves outside `plans/amateur/`. MARS keys and crypto never go in a repo and are never
given to the amateur world.

## Install

Tyr runs the install. `scripts/install_scan_unit.sh` gains three options:

```
--world mars|amateur|both
--amateur-store /srv/greybeard-store/greybeard-ale/gangleri/amateur
--own-call CALL
```

What the install does:

1. Renders the units with `GALE_WORLD` and the `GALE_AMATEUR_*` paths in the scanner, the
   engine and the catch-up, and gives the scanner `ExecReload` (reload-identity).
2. Seeds `local/amateur/own_address.txt` (mode 600, dir 700) with the call from stdin when
   the file does not exist. It keeps an existing file.
3. Makes the amateur store dirs when the store is mounted. Otherwise the launcher makes
   them.
4. Then does what it did before: stops the scanner, restarts the link and the engine, and
   starts the scanner.

The amateur call is given at install time and is never written into git.

## Not done here

- **LQA and health for the amateur world.** `ale-lqa` and `ale-health` follow MARS's word
  log only. That is accepted for now.
- **gale-term's window line.** gale-term read `channels_khz` straight from the scanner's
  socket, and that field is gone, so it should read `channels`. That is the terminal
  coordinator's to change.
- **Labels from one source.** The MARS labels come from the plans' `record` lines
  (checkerboard designators). The core's channel table is separate, so the two can
  disagree.
- **The switcher.** The first brief asked for a yield-to-nets switcher; it was dropped for
  the merged plan.
