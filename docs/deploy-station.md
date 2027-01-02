# One deploy script for a station (deploy_station)

**Layer:** deploy. This is rule 3 of Alex's working rules for the round-trip test (ROADMAP,
record of 2026-11-30 08:59Z) [1]: *"One deploy script. Every deploy copies from the checkout and
records file hashes. Preflight compares every running file, gale-key's installed copy in
/usr/local/lib included (#34), against the recorded hashes and refuses to start on any
difference. A check against the checkout alone never counts as passed."* Item 7 of the approved test protocol (ROADMAP 99308e3) [1] puts #34 here too: every deploy
refreshes gale-key's installed copy in `/usr/local/lib/greybeard-ale`, meaning `gale_key.py` and
every module it imports, `services.py` included. `--verify` fails on any difference there
(`ShippedMaps.test_gangleri_gale_key_copy_is_whole` keeps the map whole). Issue #34 [2] is the
failure that prompted it: Gangleri's gale-key ran an installed `services.py` that the checkout
had moved past, and it refused a send.

| File | What it is |
|---|---|
| `scripts/deploy_station.sh` | The way in: `--host STATION` with deploy, `--dry-run`, `--verify` or `--parse`; `--ssh HOST` |
| `tools/deploy_station.py` | The work: the map's parse, the copy, the hashes, the manifest, the comparison |
| `deploy/stations/<station>.map` | Data: every file the station's services execute or load, and where each comes from |
| `deploy/runtimes/node-linux-x64.pin` | The Node.js release Gangleri's round trip runs: version, tarball, sha256, url ("The deploy-owned runtime") |
| `/var/lib/greybeard-ale/deploy-manifest.json` | On the station: what the last deploy put there, with hashes |
| `tests/test_deploy_station.py` | The map's parse, deploy and verify on fake trees |

## Commands

```
scripts/deploy_station.sh --host gangleri            # deploy, on the station itself
scripts/deploy_station.sh --dry-run --host gangleri  # what a deploy would copy; changes nothing
scripts/deploy_station.sh --verify --host gangleri   # read-only; the harness preflight runs this
scripts/deploy_station.sh --parse --host gangleri    # the map as kind, running path, source
scripts/deploy_station.sh --ssh gangleri --verify --host gangleri   # from saga, against Gangleri's own checkouts
scripts/deploy_station.sh --ssh gangleri --host gangleri            # deploy on Gangleri from saga, sending its node
```

`--host STATION` (`gangleri` or `har`) names `deploy/stations/STATION.map` in the checkout the script runs from. A deploy or
verify refuses (exit 2) on a host whose short name is not the map's `station`. With `--ssh HOST`
the helper and the map go to HOST over ssh (the helper on stdin, the map as base64), and HOST's
own checkouts are the source. Nothing is written on HOST by `--verify`. A deploy with `--ssh` also
sends each runtime the map pins that HOST does not have ("The deploy-owned runtime", below).

Options: `--manifest FILE` (default `/var/lib/greybeard-ale/deploy-manifest.json`) and
`--home DIR` (what `~` in the map means; default the running user's home).

Exit status: 0 clean; 1 differences, or a deploy refused; 2 bad arguments, an unreadable map or
the wrong host.

## The map

One line per running file, whitespace-separated, `#` to the end of a line is a comment. `~` is
the station user's home. The map holds paths only: no frequencies, calls, serials or other values.
`tests/test_deploy_station.py` (`ShippedMaps`) fails on a long number in a map.

```
station gangleri
repo greybeard-ale      ~/greybeard-ale
repo phoenix_nest_mars  ~/phoenix_nest_mars

copy  RUNNING  REPO:PATH  USER:GROUP MODE   copied from the checkout's HEAD
run   REPO:PATH                             runs in place from the checkout; must equal HEAD
build RUNNING  REPO:PATH  USER:GROUP MODE   copied from the checkout's build output
build =        REPO:PATH                    the checkout's build output, run in place
tree  RUNNING  REPO:DIR   USER:GROUP MODE   a build output directory, copied whole
tree  =        REPO:DIR                     a build output directory, served in place
local RUNNING                               the station's own file: no checkout source; hash recorded
key   RUNNING KEY VALUE                     --fresh sets KEY = VALUE in that local file

make  REPO npm DIR                          build step: npm ci && npm run build in DIR (output DIR/dist)
make  REPO cmake SRC BUILD TARGET...        build step: cmake -S SRC -B BUILD, then those targets
retire user|system UNIT                     a unit main no longer has: deploy disables it
enable user|system UNIT                     a unit the deploy enables and starts (a path unit's watch)
unit  user|system UNIT FILE...              a long-running unit and the mapped files it runs from
job   user|system UNIT FILE...              an on-demand unit (a oneshot) and the mapped files it runs from
present RUNNING USER:GROUP MODE [optional]  a station-only file: owner and mode checked, never read
remote NAME ENVFILE HOST-VAR OPTS-VAR       a host reached over ssh; then NAME:/PATH names a file there
runtime NAME DIR REPO:PIN                   a runtime saga sends, unpacked into DIR/<the pin's version>
node  REPO:DIR PACKAGE...                   what a unit runs from DIR's node_modules with the runtime's node
package NAME                                a Debian package --fresh installs where it is missing (chrony)
```

- **copy**: the source is the file as committed at HEAD (`git cat-file`), never the working
  tree, so an uncommitted edit is never deployed.
- **run**: the service executes the checkout's own file (gale-rx, live-110a and the station
  scripts run from `~/greybeard-ale`). The running file must equal HEAD: an uncommitted edit
  that runs is a difference.
- **build**: build output is not tracked, so its source is the file in the checkout's build
  directory. A station's `make` lines build it there, from HEAD, before the deploy copies
  anything ("Build steps", below).
- **tree**: every file under the build output directory (gale-web's `apps/gale-web/dist`). A
  file in the running directory that the build output does not have is a difference.
- **local**: a file the services load that no checkout supplies: a host file such as
  `gale-key.conf`, a unit an installer renders, the MARS tables, a program from another tree. A
  deploy records its hash and never writes it. Verify compares it with the manifest only.
- **key**: one setting in a `local` line's file, a `key = value` file such as `gale-rx.conf`. The
  value is a path (`~/` is the station user's home) or one word, never a station value: a station
  value is a bare file. Only `--fresh` writes it ("A fresh station", step 6). The first line that
  sets the key takes the value, a later line that sets it goes, and a key no line sets is added at
  the end; every other line stays as it is. Deploy and verify never read it. The manifest records
  the file's hash after `--fresh` wrote it. Both maps set `gale-rx.conf`'s `ale-link` to the
  station's copy of `build/ale-link` (`docs/station-controller.md`, "ALE link control").

### Build steps

`check-services REPO:BUILD SERVICES-DIR` runs the mapped core build's service-table check
against a temporary directory containing the map's candidate service tables after building
and before copying files into place. A missing or rejected table set, failed execution, or timeout
stops the copy. The built core must support `--check-services`. The staged tables have the mapped
names, owners, groups, and modes. The check exits before loading startup settings. Dry runs only
print the check.

A `make` or `build` line prefixed `when REPO:DIR` applies only while DIR is in the checkout (tracked at the commit
deployed, or side-loaded and untracked); otherwise the deploy prints `SKIPPED` and verify leaves it out, as the
MELPe lines do for `third_party/melpe`.

A `make` line names a recipe; the map holds no commands. The deploy runs every `make` line, in
map order, at `nice -n 19`, as the station user, in the checkout:

- `npm DIR`: in `REPO/DIR`, `npm ci --no-audit --no-fund`, then `npm run build`. The output is
  `REPO/DIR/dist`. gale-web's build needs Node 18 or later (vite 6, esbuild and rollup). Har builds
  with Ubuntu noble's `nodejs` and `npm` packages (18.19.1). On a map with a `runtime node` line
  (Gangleri), the step runs that runtime's `bin/npm` by absolute path, with its `bin` first on
  `PATH` for what npm starts (tsc and vite run through `#!/usr/bin/env node`).
- `cmake SRC BUILD TARGET...`: `cmake -S REPO/SRC -B REPO/BUILD -DCMAKE_BUILD_TYPE=Release`,
  then `cmake --build REPO/BUILD -j N --target TARGET...` (N is `GALE_DEPLOY_JOBS`, default 2,
  because the scanner shares the CPU).

Builds come from HEAD. The deploy refuses, before building anything, when a tracked file under
a step's source differs from HEAD. For an npm step it also refuses on an untracked file in what the build reads: `src/`, `e2e/`,
`e2e-real/`, `public/`, `scripts/` and the top-level `index.html`, `package*.json`,
`tsconfig*.json`, `vite.config.*` and `playwright*.config.*` (tsc -b, vite and
`check-offline.mjs`). A backup directory or a script beside them is not read, so it passes. A failed build stops the
deploy before anything is copied, and the deploy prints the build's last lines.
`ShippedMaps.test_each_station_builds_what_it_copies` fails when a greybeard-ale or core `build` or
`tree` source on either station is not the output of one of its `make` lines.

The core is built on both stations from the phoenix_nest_mars checkout, with
`make phoenix_nest_mars cmake src/appliance-core BUILD appliance-core`. BUILD is
`build/appliance-core-release` on Gangleri and `src/appliance-core/build` on Har, the directory
each station's `build =` line and unit already name. The deploy builds the core in place and
restarts nothing. `--fresh` moves the checkout to saga's `feat/appliance-core` and restarts the core
on that build ("A fresh station").

Har's steps match its in-place builds (`docs/har-dev-host.md`):

- `cmake .` into `build` makes `ale-rx`, `appc_rx`, `ale-engine` and `ale-link`.
- `cmake third_party/m110-modem` into `build/rx-modem` makes the modem set and `m110_lan`.
- `npm apps/gale-web` makes the `dist` the core serves in place.

The decoder's `build/rx-bin` is copied from those outputs. So is the engine's verdict hook's modem
set in `~/greybeard-ale/bin` (`m110a_rx`, `m110d_rx` and `modem_tx_wav` from `build/rx-modem`,
`reencode_check.py` from `third_party/m110-modem`), as on Gangleri (#38).
`scripts/ale_engine_station.sh` looks for that set when the engine starts, so an engine that
started without it gives no verdict until it is restarted. One thing is not built:
`m110a_tx_file`. `scripts/install_rx_sched.sh` builds it with a g++ line that no recipe covers, so on
both stations it is a `local` file.

On Har, the npm step rewrites the `dist` the core serves while the deploy runs.

### Long-running units (#35)

A `unit` line names a unit that runs all the time and the mapped files it runs from. A file is
named by its running path, or as `REPO:PATH` for a file run from the checkout. Several lines for
one unit add up, and the parse refuses a file the map does not map. List what the unit loads at
start: its program, the modules it imports, its scripts, its tables and its unit files. Leave out
what it starts fresh for each job (gale-tx, the decoder's binaries, the verdict hook), because a
new copy of those is picked up on the next job. The kiosk's lines name the gale-web it serves (Gangleri's
`/opt/gale/web`, Har's `apps/gale-web/dist`): a kiosk page never reloads itself, so it shows the build it loaded
when the kiosk started until the kiosk restarts. A deploy that replaced gale-web makes verify name the kiosk, and
`--fresh` restarts it.

The deploy records each unit's state and start time in the manifest (`units`) before the caller
restarts anything. Verify works out each unit's start from `ActiveEnterTimestampMonotonic`: now,
less the time since the unit entered `active`. It then stats each of the unit's files. The
wall-clock `ActiveEnterTimestamp` is no use on a host with no RTC. The DRAWS Pi starts its units
before chrony sets its clock, so its stamps read two days early. A file whose mtime is a second or
more after the unit's start is a difference that names the unit to restart. A copy, a build and
a checkout that moves all write new mtimes, so this catches what `/proc/PID/exe` cannot: a python
module, a script, a table or a unit file changed after the service started. A unit that is not
active, or whose start systemd cannot report, is a difference too.

### On-demand units (job lines)

`job user|system UNIT FILE...` is the on-demand form of a `unit` line, for a unit that runs when
asked and then stops: Gangleri's `gale-roundtrip.service` and `gale-roundtrip-preflight.service`.
While it is not running there is nothing to check, because it reads its files when it next
starts. While it runs (`activating` for a oneshot), each of its files must be older than its
start, read from `InactiveExitTimestampMonotonic`. A running oneshot has no
`ActiveEnterTimestamp` yet. A changed file is then named with the unit to restart. The manifest
records a job like a unit, with `"job": true`. A unit is either on `unit` lines or on `job` lines,
never both, and a job runs on the deploying host.

The round trip's job lines name what it runs (#39):

- `tools/agent_walk.py`, the runner (`t3` in `gale-roundtrip.service`, `t2` in
  `gale-roundtrip-preflight.service`);
- `scripts/deploy_station.sh` and `tools/deploy_station.py`, which its preflight runs
  (`deploy_station.sh --verify`);
- for `gale-roundtrip.service` only, the Playwright round trip `t3` runs:
  `apps/gale-web/playwright.roundtrip.config.ts` and every tracked file under
  `apps/gale-web/e2e-roundtrip/`;
- its unit file, and the env file (stat'ed for its time only).

All of them except the unit and env files are `run` lines too, so they are in the manifest and its
`manifest_id`. `ShippedMaps.test_gangleri_maps_the_round_trip_harness` fails when a new
`e2e-roundtrip` file is not mapped.

### Station-only files

`present RUNNING USER:GROUP MODE` names a file that must exist on the station with that owner and
mode, and that never comes from a checkout: Gangleri's `/etc/greybeard-ale/gale-roundtrip.env`,
root:mint 0640, which holds addresses. Verify only stats it. Nothing reads, hashes, copies or
records it, and it is not in the manifest or its `manifest_id`. With `optional` last, an absent
file passes, and one that is there must still have that owner and mode. The DRAWS Pi's
`tx-enabled` is like that: it exists only while the dummy load is confirmed. A `unit` line may
name a `present` file; its mtime is all verify reads.

### Retired units

`retire user|system UNIT` names a unit that main no longer has, but that a station may still have
installed. The deploy runs `systemctl [--user] disable --now UNIT` (system units through
`sudo -n`) when the unit is enabled or active. Verify names a retired unit while it is enabled or
active, and also when systemd cannot be asked. Gangleri retires `ale-world.path` and
`ale-world-restart.service`: eae0299 removed `scripts/ale_world_restart.sh` and
`scripts/lib_world.sh`, and `scripts/install_scan_unit.sh` disables both units.

A program's imports are part of what it runs. `ShippedMaps.test_every_local_import_is_mapped`
fails when a mapped `tools/*.py` imports, or runs by path (`os.path.join(HERE, "x.py")`), a
sibling tool that is not mapped beside it. It checks each directory separately, so an installed
copy such as gale-key's `/usr/local/lib/greybeard-ale` must carry its own modules.

## The deploy-owned runtime (Gangleri's node)

**Why.** T3 runs `npx playwright test` in `apps/gale-web` (`tools/agent_walk.py`, `t3_argv`).
`@playwright/test` 1.65.1 declares `engines.node >=20` (`apps/gale-web/package-lock.json`), and
Playwright exits on any older node at start (`playwright-core/lib/bootstrap.js`,
`minimumMajorNodeVersion = 20`). Gangleri and Har run noble's `nodejs` 18.19.1+dfsg-6ubuntu5 as
`/usr/bin/node` (Tyr's read-only check, 2026-11-30). npm only warns on an engines miss, and vite
builds on 18, so without this the deploy and verify pass while t3 fails. The station's apt
sources are not changed, and the station never downloads anything: Gangleri cannot fetch saga
(#32), and whether it reaches the internet is not known.

**The pin.** `deploy/runtimes/node-linux-x64.pin` names one release: `version`, `file` (the
linux-x64 tarball), `sha256` (the release's own, from its `SHASUMS256.txt`) and `url`. Its comment
cites the release. The map holds no version: Gangleri's line is

```
runtime node  ~/.local/lib/greybeard-ale/runtimes  greybeard-ale:deploy/runtimes/node-linux-x64.pin
node  greybeard-ale:apps/gale-web  @playwright/test ws
```

**From saga.** `scripts/deploy_station.sh --ssh gangleri --host gangleri` runs
`tools/deploy_station.py ssh-deploy`. For each `runtime` line it reads the pin at HEAD of the
checkout the script runs from, and asks the station (one read-only ssh call) for the sha256
recorded beside `DIR/<stem>`. When that is already the pin's, nothing is sent. Otherwise it
fetches the tarball into the cache (`local/runtimes` in this checkout, git-ignored; `--cache DIR`),
unless the cache already holds it, and checks its sha256 against the pin. A cached file that does
not match refuses and is left alone. A fetched one that does not match is kept as
`FILE.bad-<UTC>` and refuses. Either way nothing is sent. `deploy_station.py fetch --map MAP`
does only the fetch and the check, here.

**On the ssh stdin.** The station runs `python3 -I -c BOOT deploy ... --runtime-stdin`. The
stream is the helper's length and bytes, which BOOT runs, then one JSON line naming each payload
(`name`, `sha256`, `size`), then the payloads. The helper refuses a short payload, a sha256 that is
not its header's, and bytes after the last payload. `--verify` and `--parse` over ssh are as before.

**On the station.** Before it builds anything, the deploy refuses, changing nothing, when:

- the tarball sent is not the station checkout's own pin;
- the runtime is not installed at its pin and nothing was sent (a deploy run on the station itself
  never installs it: deploy from saga);
- the pin's version misses an `engines.node` in the closure of a `node` line's packages in
  `package-lock.json` (`@playwright/test`, `playwright`, `playwright-core`, `ws`).

Then it unpacks the tarball into `DIR/<stem>.deploy-new-<UTC>`, refusing a member outside
`<stem>/`, writes `.deploy-runtime.json` (the pin's values and `bin/node`'s sha256) beside it,
and renames it to `DIR/<stem>` (`INSTALLED`). Each version has its own directory; an older one is
never removed, and anything already at `DIR/<stem>` is kept as `.bak-deploy-<UTC>`. After the
build, it refuses to copy anything while a `node` line's checks fail (below).

**The units.** `gale-roundtrip.service` and `gale-roundtrip-preflight.service` set
`Environment=PATH=/home/mint/.local/lib/greybeard-ale/runtimes/<stem>/bin:` followed by systemd's
own search path. So t3's `npx` and the node it starts are the runtime's.
`ShippedRuntime.test_round_trip_units_run_the_pinned_node` holds that path to the pin. To move
the pin, change the pin file and both units' `PATH=` together.

**Recorded and verified.** The runtime is one manifest record, kind `runtime`: `DIR/<stem>/bin/node`
with its sha256, so it is in the `manifest_id`. A `node` line adds these checks to verify, and
therefore to T2's preflight:

- `bin/node --version` is the pin's version, and the pin meets the engines above;
- `bin/npm` and `bin/npx` are executable;
- every package installed in the directory's `node_modules` is the version `package-lock.json`
  names, and every package in the named packages' closure is installed. A platform's optional
  build that npm skipped, such as `fsevents`, is not required.

Har has no `runtime` or `node` line: nothing on Har runs Playwright. T3 reaches Har through
`bash -s` scripts and its kiosk relay, which is python (`gale-kiosk-walk-relay`).

## Deploy

1. Refuses, changing nothing, when: a checkout is not a git checkout; a run source is not
   tracked at HEAD or its file differs from HEAD; or a build step's source has an uncommitted
   edit (or, for npm, an untracked file). Then it installs a runtime saga sent, or refuses as
   "The deploy-owned runtime" says.
2. Runs the build steps. Then it refuses, copying nothing, when a copy source is not tracked at
   HEAD or a build output is still missing. `--dry-run` builds nothing: it prints
   `WOULD BUILD` for each step, and `WOULD COPY ... (after the build: ...)` for each file that
   only the build will make. Its other `WOULD COPY` lines compare against the build outputs as
   they stand before the build.
3. For each copy, build (copied) and tree line whose running file differs from its source, or
   whose owner or mode differs from the map: the old file goes to
   `RUNNING.bak-deploy-<UTC>`, and the new one is written beside it and renamed into place. A
   tree is staged as `RUNNING.deploy-new-<UTC>`; the old directory becomes
   `RUNNING.bak-deploy-<UTC>`, and the staged one takes its name. Files whose owner is not the
   running user, or whose directory it cannot write, are written through `sudo -n`.
4. Runs `systemctl daemon-reload` (`--user` for `~/.config/systemd/user`) when it changed a unit
   file under `/etc/systemd/system` (`RELOADED` lines). When it changed a file in
   `/etc/tmpfiles.d`, it runs `systemd-tmpfiles --create` on it (`CREATED from` lines), so the
   directory exists now, not only after the next boot.
5. Disables each retired unit that is still enabled or active (`DISABLED` lines). Then, for each
   `enable` line whose unit is not both enabled and active, it runs `systemctl enable --now`
   (`ENABLED` lines). A path unit's start only starts its watch. But if its `PathExists=` (or
   `PathExistsGlob=`) target is already there, starting the watch starts the service at once, so
   the deploy holds that one: `REFUSED enable UNIT: its trigger ... is there`, and exit 1 after the
   manifest is written. Remove the trigger and deploy again. It starts no other unit.
6. Writes the manifest, keeping the last one as `deploy-manifest.json.bak-deploy-<UTC>`, and
   prints its `manifest_id`. Then writes greybeard-ale's `DEPLOYED_COMMIT` (its HEAD, 40 hex),
   which `scripts/ale_engine_station.sh` and `scripts/ale_scan_gangleri.sh` print at start (#37).
7. Restarts nothing. The caller restarts the services whose files changed, as the `BUILT` and
   `COPIED` lines name them. A build run in place (`build =`) is replaced by step 2, so its
   service runs the old build until it restarts. Verify names it until then (below). The plain
   deploy still restarts nothing; `--fresh` restarts what verify would name ("A fresh station", step 9).

## The manifest

`/var/lib/greybeard-ale/deploy-manifest.json`, mode 0644, owned by root unless the deploying
user owns the directory:

```json
{
 "format": 1,
 "station": "gangleri",
 "commit": "<greybeard-ale HEAD at the deploy, 40 hex>",
 "deployed_at": "2026-11-30T12:00:00Z",
 "deployed_by": "<station user>",
 "map": "deploy/stations/gangleri.map",
 "map_sha256": "<sha256 of the map's text>",
 "checkouts": {
  "greybeard-ale":     {"path": "/home/<user>/greybeard-ale",     "commit": "<40 hex>"},
  "phoenix_nest_mars": {"path": "/home/<user>/phoenix_nest_mars", "commit": "<40 hex>"}
 },
 "manifest_id": "<64 hex>",
 "units": [
  {"scope": "system", "unit": "gale-rx.service", "active_state": "active",
   "started": "2026-11-30T01:25:36Z", "started_unix": 1796001936,
   "files": ["/home/<user>/greybeard-ale/tools/gale_rx.py", "..."]}
 ],
 "files": [
  {"running_path": "/usr/local/lib/greybeard-ale/services.py", "kind": "copy",
   "repo": "greybeard-ale", "source": "tools/services.py",
   "source_path": "/home/<user>/greybeard-ale/tools/services.py",
   "sha256": "<64 hex>", "owner": "root", "group": "root", "mode": "0644"}
 ]
}
```

- `commit` is greybeard-ale's HEAD; `checkouts` gives every repo's.
- `units` records each `unit` line's unit as the deploy found it, before any restart. Verify
  reads the live start time, not this one.
- `manifest_id` is the sha256 of the sorted file list with hashes. Sort `files` by
  `running_path`, write one line `<sha256>  <running_path>\n` per file (two spaces, as
  `sha256sum` prints), and hash the UTF-8 text. The same running files at the same hashes give
  the same id, whatever the time, the user or the commits. So the round-trip summaries (T1, T2)
  record it to show that both legs ran the same files. Verify recomputes it, and a mismatch is a
  difference.
- `files` has one record per running file; a tree has one per file under it.
- `kind` is the map line's kind; a runtime's record is `runtime`, for its `bin/node`.
- `repo`, `source` and `source_path` are null for a `local` file.
- `sha256`, `owner`, `group` and `mode` are read from the running file after the copy.

## Verify

Read-only: it reads files, runs `git rev-parse`, `ls-tree` and `cat-file`, and uses
`sudo -n sha256sum` or `sudo -n cat` only for a file the user cannot read. It prints one line per
difference, then a summary:

```
DIFF <path>: <reason>
verify <station>: N differences (checkouts: greybeard-ale <12 hex>, phoenix_nest_mars <12 hex>; manifest_id <64 hex|none>)
```

or `verify <station>: ok, ...` and exit 0. Differences:

| Reason | Meaning |
|---|---|
| `no manifest at ...` | Nothing was deployed by this script. Verify fails: the checkout alone never passes |
| `manifest is for station X` / `manifest format N` | The wrong or an unknown manifest |
| `manifest_id does not match its file list` | The manifest was edited by hand |
| `the map changed since the deploy` | The map's sha256 is not the recorded one |
| `checkout R is at C, the deploy recorded D` | The checkout moved after the deploy: deploy again |
| `missing or unreadable` | The running file is not there |
| `differs from R:PATH at HEAD` | A copy that is not the checkout's (#34's case) |
| `differs from HEAD (an uncommitted edit runs)` | A run file edited in the checkout |
| `differs from the build output PATH` | A copied build or tree file that is not the checkout's build |
| `not tracked at R HEAD` / `no build output at PATH` / `no build output directory at PATH` | The checkout cannot supply the file |
| `in DIR but not in the build output` | A stale file in a copied tree |
| `not in the manifest` / `in the manifest, not in the map` | The map and the manifest disagree |
| `differs from the manifest's sha256` | The file changed after the deploy |
| `owner or mode U:G MODE, the manifest recorded ...` | Its owner or mode changed after the deploy |
| `owner or mode U:G MODE, the map says ...` | A copied file's owner or mode is not the map's: the next deploy sets it |
| `process PID runs an older build than the file on disk ...: restart it` | A running process's executable (`/proc/PID/exe`) is not the mapped file as it is now: the file was replaced after the process started |
| `retired user (or system) unit is E, A: deploy disables it` / `systemd cannot be asked` | A retired unit is still on, or its state cannot be read |
| `changed T, after UNIT started S: restart UNIT` | A file a long-running unit runs from changed after it started (#35) |
| `user (or system) unit is STATE, not running` / `systemd cannot be asked when it started` | A long-running unit is down, or its start cannot be read |
| `DEPLOYED_COMMIT: says C, the checkout is at H` | The commit the station scripts print is not the checkout's (#37) |
| `node V is not installed at DIR...` / `DIR was unpacked from a tarball with sha256 ...` | The runtime is not the pin's: deploy from saga |
| `differs from what the deploy unpacked (.deploy-runtime.json)` | The runtime's `bin/node` changed after the deploy unpacked it |
| `reports V, the pin says W` / `does not run` | The runtime's node is not the pin's version |
| `node V does not meet P's engines.node 'R'` | The pin is older than a package a `node` line names needs |
| `installed V, package-lock.json says W` / `not installed (npm ci ...)` | `node_modules` is not the lockfile's |
| `missing (a station-only file ...)` / `owner or mode ..., the map says ...` on a `present` file | A station-only file is absent or has the wrong owner or mode |

**Running processes.** For every mapped file, verify finds the processes whose executable it
is: `/proc/PID/exe`, with the kernel's ` (deleted)` mark taken off. It hashes what each one runs
through that link. A process whose binary was replaced on disk after it started is a difference
until it restarts. Another user's processes are read with one `sudo -n stat` call; a process
that cannot be read is left out. This only covers binaries. A python tool's process runs
`/usr/bin/python3`, so the long-running units' start times (above) cover python files instead.

**What verify cannot see.** A build run in place (`build =`) is its own source, so the
checkout cannot say which commit it was built from. A station's `make` lines build it from HEAD
at the deploy, and the manifest pins the hash and the checkout's commit. So a rebuild after the
deploy, or a checkout that moves, is a difference. The core is one of them: its `make` line builds it from
the phoenix_nest_mars checkout's HEAD.

## The DRAWS Pi (Har's 857Draws unit)

The Pi behind Har is part of Har's deploy: its files are lines in `har.map`, in Har's manifest
and its `manifest_id`.

**One map, not two.** The source checkout, the ssh login and the deploy all live on Har. A map
of its own would need a manifest of its own, and a host to run on that has no checkout.

**How it is reached.** `remote pi ~/.config/draws-station/upstream.env DRAWS_PI_HOST
DRAWS_PI_SSH_OPTS` reaches the Pi exactly as `draws-send` does: it sources that settings file
with bash, then runs `ssh -T -o BatchMode=yes -o ConnectTimeout=10 <DRAWS_PI_SSH_OPTS>
<DRAWS_PI_HOST>`. The map holds no address.

**Har's login to the Pi comes from Har's bare files.** Two `bare` lines on `har.map` place them, and only
`--fresh` writes them ("A fresh station", step 6):

- `draws/upstream.env` lands at `~/.config/draws-station/upstream.env`. Its `DRAWS_PI_HOST` is the Pi's wired
  (eth0) address. The Pi's eth0 and wlan0 sit on the same subnet, so the port that carries Har's traffic
  follows the address Har names. On 2026-12-02 the settings file named the Wi-Fi address, and after a Wi-Fi
  re-association draws-send stalled 6.4 s before PTT on an ALE call. Its `DRAWS_PI_SSH_OPTS` names the pin file
  below as `UserKnownHostsFile`, alongside `StrictHostKeyChecking=yes`.
- `draws/pi_known_hosts` lands at `~/.config/draws-station/pi_known_hosts`. It holds the Pi's host keys under
  its wired address, so the pin comes from the bare files and not from Har's own `~/.ssh/known_hosts`.

A `--fresh` reaches the Pi on the login it read when it started, so its own Pi steps use the old route. Every
process started after it, the restarted gale-rx included, sources the new file.

**Reading the Pi.** One probe per run, as the Pi's login user, runs `python3 -I` there. It stats
every mapped and `present` file, hashes only the mapped ones, and reads each Pi unit's state and
monotonic start. It never opens a `present` file, so `station.env`, `channels` and `tx-enabled`
are never read. An unreachable Pi is a difference that names the remote.

**Writing the Pi.** A copy goes through `sudo -n python3 -I -c` on the Pi, keeping
`PATH.bak-deploy-<UTC>` there. A unit file changed under `/etc/systemd/system` runs the Pi's
`systemctl daemon-reload`. The deploy enables, starts and restarts nothing on the Pi.

**The one key in a station-only file.** Present files are never read on Har; the one allow-listed
key is edited on the Pi. Alex ruled the Pi's PTT lead to about 100 ms on 2026-12-01, and no one
edits the Pi by hand. So `har.map` carries `key pi:/etc/draws-station/station.env PTT_LEAD_MS 100`.
- **What the map allows.** A `key` line on a remote names a `present` file, and only
  `PTT_LEAD_MS` in a file named `station.env` (`deploy_station.py` `REMOTE_KEYS`). The value is a
  whole number of ms from 50 to 500. Anything else refuses the map.
- **How it is written.** `--fresh` alone writes it; deploy and verify never do. It goes through the
  deploy's own route to the Pi: the same plain ssh and the same `sudo -n python3 -I -c` as a copy,
  running `KEY_PY` there. It runs once to check, before anything changes, and once to set, with the
  other setup files.
- **What `KEY_PY` does.** It refuses unless the file has exactly one `PTT_LEAD_MS=` line. It changes
  that line only, so every other byte stays as it was. It keeps `station.env.bak-fresh-<UTC>` beside
  it with the file's owner and mode, writes atomically with that owner and mode, and reads the
  value back.
- **What comes back to Har.** Only the old and new values and the file's hashes before and after.
  They go in the core backup as `setup/remote-key-PTT_LEAD_MS.json`, never the file.
- **When it is refused.** A Pi that refuses `sudo -n`, or a file without exactly one such line,
  refuses `--fresh har` at exit 2 before anything changes, and names why. Nothing prompts and no one
  is asked. The file stays a `present` line for every other check.

**The go? before PTT on, deployed in one run** (issue #95). Three files carry it: the Pi's `draws-txwav` and Har's
`draws-send`, both `copy` lines from the `draws` repo, and gale-rx's `tools/gale_rx.py` and `tools/radio_head.py`,
which are `run` lines. `--fresh har` moves the `draws` checkout to saga's `feat/appliance-core` head and the
greybeard-ale checkout to its `main`, then deploys, then restarts what verify names. So:

1. The deploy copies `draws-txwav` to the Pi and `draws-send` to `~/.local/bin`. Each runs fresh for every order,
   so each is in use from its copy on.
2. gale-rx, already running, keeps its old code until step 9 restarts it. It sets no `DRAWS_SEND_GO`, so nothing
   asks `go?`.
3. The restarted gale-rx sets `DRAWS_SEND_GO` for each ARQ order, and the new `draws-send` and `draws-txwav` are
   already there.

Each mixed state on the way is safe, because both sides are opt-in. An old `draws-send` ignores `DRAWS_SEND_GO`, so a
frame keys as before. A new `draws-send` without the variable asks nothing. An old `draws-txwav` ignores
`DRAWS_TXWAV_GO`, so it never asks, and draws-send has nothing to answer. The phoenix_nest_mars branch merges into
`feat/appliance-core` before greybeard-ale's reaches `main`, so `--fresh` never deploys a gale-rx that expects a
go without the scripts that give it.

**The source.** The `draws` repo is `~/draws-pi-src` on Har: a detached worktree of
`~/phoenix_nest_mars`. The deploy copies the Pi's scripts, and Har's side of the unit, from it.
`--fresh har` moves it to saga's `feat/appliance-core` head (Alex, 2026-12-01), the same way it moves
the greybeard-ale and core checkouts ("A fresh station", "The core it deploys"):
- **On saga,** it reads the checkout's HEAD over ssh, read only. It refuses (exit 2), with nothing sent,
  when saga's `/opt/repos/phoenix_nest_mars.git` has no `feat/appliance-core`, when the checkout has no
  HEAD, or when its HEAD is not an ancestor of the branch head: a station-only commit, main's own
  commit, or a commit of another line such as `feat/draws-station`. Otherwise it sends a bundle of the
  branch from that HEAD, or nothing when the checkout is there already.
- **On Har, before step 1's dry run,** the checkout must be clean (no change to a tracked file) and still
  at the commit saga read, and no untracked file may stand where the new commit adds one. Each refuses
  (exit 2) with nothing changed. The bundle is fetched into the object store it shares with
  `~/phoenix_nest_mars`, which writes only objects and the worktree's `FETCH_HEAD`, and the dry run checks
  the deploy against the commit being deployed.
- **The move** is a fast-forward (`git merge --ff-only`) before the build (step 3). The worktree
  stays detached. Nothing is forced, reset or checked out over a change.

It is named `MOVED the draws checkout ... (fast-forward)` in the log. Before 2026-12-01 nothing moved it,
so a change to the Pi's scripts never reached the Pi.

| On the Pi | From `stations/draws-pi` | Owner, mode |
|---|---|---|
| `/usr/local/bin/draws-txwav`, `draws-txplay`, `draws-ptt`, `draws-setfreq`, `draws-rtp`, `draws-rxrec`, `draws-findcat`, `draws-findport` | `bin/` | root:root 0755 |
| `/etc/systemd/system/draws-ptt-safe.service`, `draws-rtpsend.service`, `draws-rxrec.service`, `rigctld-draws.service`, `draws-txplay.service` | `systemd/` | root:root 0644 |
| `/etc/asound.conf`, `/etc/default/gpsd`, `/etc/chrony/conf.d/draws.conf`, `/etc/draws-station/rtp.env` | `alsa/asound.conf`, `config/gpsd`, `config/chrony-draws.conf`, `config/rtp.env` | root:root 0644 |
| `/usr/local/bin/draws-txmeter` | none: in no branch of phoenix_nest_mars | `local` |
| `/etc/draws-station/station.env` | none: the unit's ports, rig and `TX_ENABLE_*` | present, root:root 0644 |
| `/etc/draws-station/channels` | none: the authorised channel list, from `draws-chanload` | present, root:audio 0640 |
| `/etc/draws-station/tx-enabled` | none: the transmit gate, written by gale-rx | present, root:root 0644, optional |

Har refreshes the Pi's authorised list on every deploy, after `--fresh` has installed any station
tables, and before each gale-rx start (#184). Both run `channels.py draws-install`, which passes
the full authorised list to `draws-chanload` on stdin. A refused table or failed load stops the
deploy or service start. Dry runs and verify leave the list alone.

The owners and modes are those of the CHECKLIST's install block (step 4) and steps 18 and 23.

**Har's side.** These come from the same checkout:

- `/usr/local/bin/draws-rtp`, `draws-rtprecv.service`, the sysctl file and the two snd-aloop
  files, root 0755 or 0644.
- `~/.local/bin/draws-send`, `draws-pull` and `draws-chanload`, rayven 0755.

Har's own `/etc/draws-station/rtp.env` names Har's port, so it is `local`.

**Units.** On the Pi, `draws-rtpsend` lists `draws-rtp`, `rtp.env`, `asound.conf` and its unit
file; `rigctld-draws` lists `station.env` and its unit file; `draws-ptt-safe` lists its unit file;
`draws-txplay`, the transmit device held open (Alex, 2026-12-01), lists `draws-txplay`, `station.env`,
`asound.conf` and its unit file. `draws-txwav` and `draws-ptt` start for each job, so no unit lists them.
The deploy starts no unit, so `draws-txplay` comes up through `draws-rtpsend.service`, which wants it:
`--fresh` restarts `draws-rtpsend` when its unit file changed after its start, and systemd starts
`draws-txplay` with it. Until it runs, draws-txwav plays with aplay and logs that it did. The plain deploy restarts
none of them: the caller restarts the one verify names. `--fresh` restarts a running Pi unit whose
files changed after its start, over the same ssh with `sudo -n systemctl restart` ("A fresh
station", step 9).

Not mapped: the lines the install block adds to `/boot/firmware/config.txt` (an edit to a file,
not a file), the codec levels `alsa/yaesu-data.amixer` sets (a command, not a file), and the
spool directories.

## The round-trip units (Gangleri)

Test protocol item 9: the round trip runs as a systemd unit on Gangleri, never by an agent. The
deploy copies both units from `deploy/units/` to `/etc/systemd/system` (root 0644) and reloads
systemd when they change. Neither has an `[Install]` section, so neither can be enabled.

**The kiosk's Run test (core #8).** The core makes `/run/gale-roundtrip/start`.
`gale-roundtrip-start.path` (`PathExists=/run/gale-roundtrip/start`, `Unit=gale-roundtrip.service`,
`WantedBy=paths.target`) then starts the round trip. This path unit is the one unit here that the
deploy enables: an `enable system gale-roundtrip-start.path` line in `gangleri.map`. Its trigger
lives in `/run/gale-roundtrip`, which `deploy/units/gale-roundtrip.tmpfiles` makes as
`/etc/tmpfiles.d/gale-roundtrip.conf`: `d /run/gale-roundtrip 0770 mint mint -`. The core runs as
mint on Gangleri, so the core can write it, and group mint lets the service remove it. The map
checks it with `present /run/gale-roundtrip mint:mint 0770`.

`gale-roundtrip.service` removes the trigger first: `ExecStartPre=-/bin/rm -f
/run/gale-roundtrip/start`, as mint. The leading `-` means a missing trigger, as with
`systemctl start gale-roundtrip`, never fails the run. Once it is removed, the path unit can fire
again for the next Run test.

| Unit | Started by | Runs | Summary |
|---|---|---|---|
| `gale-roundtrip.service` | `systemctl start gale-roundtrip`, or the kiosk's Run test entry | `tools/agent_walk.py t3` (T3: keys, on the dummy load) | `/var/lib/gale-roundtrip/last.txt` |
| `gale-roundtrip-preflight.service` | `systemctl start gale-roundtrip-preflight` | `tools/agent_walk.py t2 --summary-dir /var/lib/gale-roundtrip --stem preflight` (T2, read only) | `/var/lib/gale-roundtrip/preflight.txt` |

How both units run:

- **Process:** `Type=oneshot`, `User=mint`, no `Restart=`, from `WorkingDirectory=/home/mint/greybeard-ale`.
- **Environment:** `HOME=/home/mint`.
- **State:** `StateDirectory=gale-roundtrip` with `StateDirectoryMode=0755`, so systemd makes
  `/var/lib/gale-roundtrip` mint's and readable by others, and `UMask=0022`, so the summaries
  land 0644 and the `runs/<id>` directories 0755. The core's user reads them there for the
  kiosk's Run test status (`roundtrip_status` reads `preflight.*` and `last.*`).
- **Timeouts:** `TimeoutStartSec` is 1 h for the run and 30 min for the preflight. Inside the run,
  the round trip's T3 test waits up to `GALE_RT_WAIT_MS` (60 s when not set, and never more) for each step, and
  Playwright stops the test at 45 min.
- **What t3 needs on Gangleri:** node 20 or later and `apps/gale-web/node_modules` in the
  checkout, because it runs the round trip with `npx playwright test`. The deploy supplies both: the
  runtime ("The deploy-owned runtime"), which both units put first on `PATH`, and the npm step's
  `npm ci`. The T3 test drives both kiosks through their relays and takes no `browser` fixture
  (`e2e-roundtrip/roundtrip.spec.ts`), so it starts no browser of its own and needs no Playwright
  browser download.
- **Guard:** `tools/agent_walk.py t3` refuses an on-air run outside `gale-roundtrip.service` (its
  `under_unit` guard), before it reads either station. `t2` keys nothing, so it runs anywhere,
  and the preflight has its own unit. It passes `--summary-dir` because only `t3` under its unit
  defaults to the state directory, and `--stem preflight` so it writes `preflight.json` and
  `preflight.txt` beside t3's `last.json` and `last.txt`.

Both read `EnvironmentFile=/etc/greybeard-ale/gale-roundtrip.env`, root:mint 0640. It is
station-only: it holds addresses, it is never in the repo, and the map names it only on a
`present` line. The runner reads its values from the environment as `GALE_RT_<NAME>`:

| Variable | What it is |
|---|---|
| `GALE_RT_GANGLERI_ADDR` | Gangleri's address |
| `GALE_RT_HAR_ADDR` | Har's address |
| `GALE_RT_SERVICE` | The service the round trip runs in. When not set, the one service both stations' tables have worked and able to send (T2 on one station, `--station`: that station's table); none or several is refused |
| `GALE_RT_WAIT_MS` | How long the T3 test waits for each step (60000 when not set, and never more) |

T2 and T3 need both addresses. `GALE_RT_AREA`, which the retired suite used, is no longer read.
Nothing in the env file confirms the dummy load. `t3` reads each station's root-held
`steps.dummy_load.ok`, and exits 2, "dummy load not confirmed", when it is not set on either
station (Alex, 2026-11-30). It never renews or supplies it.

Exit status, as the unit's result: 0 pass, 1 fail, 2 refused, 3 driver error. Any of the last
three leaves the unit `failed`, and the summary names the first failure.

## A fresh station (ROADMAP 4.1 rule 12)

`scripts/deploy_station.sh --fresh --host STATION` runs from saga (`tools/fresh_station.py`). It sets the
station up from blank from its bare files, deploys, and runs T2 on that station alone
(`agent_walk.py t2 --station STATION`). Alex ruled this on 2026-11-30: *"The T2 after --fresh on one
station must check only that station; both get checked once both are fresh, before T3."* So
`tools/fresh_station.py t2` runs T2 on both stations, read only, with the bare files' addresses. Its log
is `local/fresh/both-<UTC>.log`, and its summary `local/fresh/both-<UTC>-t2/last.txt`. Choice 6 of
`scripts/test-menu.sh` runs it after both `--fresh` runs and before T3. The `--fresh` exit code is the gate: 0 pass, 1 a step
failed, the station records were breached, or T2 failed (T2's own code when it is 2 or 3), 2 refused with nothing
changed. A records breach fails the run (`FAILED records`), and T2 is not run over it. `--dry-run` reads only and changes nothing. The log is `local/fresh/<station>-<UTC>.log` in the
checkout it runs from, and T2's summary `local/fresh/<station>-<UTC>-t2/last.txt`. Every value is masked by its
role.

**A commit that is not merged is not deployed (#230).** Before it changes anything, `--fresh` (not `--dry-run`, which changes nothing) refuses (exit 2) a
greybeard-ale commit that is not an ancestor of saga's `main`, and `scripts/deploy_station.sh --ssh` (not `--dry-run`),
`deploy_gangleri.sh`, `deploy_engine.sh` (not `--dry-run`) and `deploy_recorded_decode.sh` do the same
(`tools/fresh_station.py saga-main [--ref REF]`; exit 2 and the reason when REF is not on saga main).

**A core that will not start (#226).** When no core process runs, `--fresh` stops the unit and repairs the core.
It does this even if the launcher keeps the unit active. The core's last command line is the newest earlier `--fresh`
backup's `argv.nul`, else `core.argv`. When the installed core's own `--check-services` (the map's `check-services`
line) refuses a table, `--fresh` puts back, after the stop and before installation, the newest
`TABLE.bak-deploy-*` copy the core accepts. The refused file stays beside it as `TABLE.refused-fresh-<UTC>`, and any
copy tried and rejected as `TABLE.tried-fresh-<UTC>-N`. A refused table with no earlier copy refuses the run before
anything changes. If no copy passes, the run fails with the refused table back in place.
More than one core process still blocks the run.

**The bare files.** These are one folder per station, the master on saga in
`~/.local/share/greybeard-ale/station-bare-files/<station>/` (or `--bare-from DIR` or `--bare-from HOST:DIR`).
They are never in a repo. They travel on the ssh stdin and in the process environment only. `MINIMAL.md` there
names each file. The map says where each lands:

- `bare RUNNING BARE-PATH USER:GROUP MODE`: a station-value file. Only `--fresh` writes it. Deploy and
  verify never read it. The manifest records it by name, owner and mode, with `sha256` null, and
  `manifest_id` counts it as `-  PATH`. A bare line for `core.argv` names the unit file whose ExecStart is the
  core's command line (Har). Without one, the launcher builds that line (Gangleri).
- `clear GLOB`: a setup slot. `--fresh` moves aside every file there that no copy or bare line names, and
  verify names one. That is how a station works only the services its bare files hold.
- `services/`, `channels/` and `radios` bare files must be byte-identical to the checkout file the map copies
  there. The map's copy line installs them.

**On saga, before anything is sent,** `--fresh` refuses (exit 2) when the bare files are incomplete: no
`core.argv`, no single valid `--station`, a `--db-dir` outside the station's store directory, no `--api-port`, no
service table, a worked table's identity file missing or not holding the station call, a file no line places, a
bare line whose file is missing, a `book.csv` row that is not the other station's identity address, or a
`gale-roundtrip.env` address that is not its station's. It also refuses a `core-channels.csv` that lacks a
worked, transmitting service's park channel or names a channel outside the controller's table, and a
`core-settings.conf` whose `ptt-line` is not `gale-key.conf`'s. It refuses a `ram/run-greybeard-tx.mount` that is not
the RAM outbox's capped, private tmpfs, and a `gale-key.conf` whose `outbox` or `keyed-dir` is not in it ("The RAM
outbox", below).

**On saga, then,** it refuses (exit 2) while `gale-roundtrip.service` or `gale-roundtrip-preflight.service` is
active or activating on either station. A round trip drives both stations, and on 2026-11-30 a `--fresh` during
T3 stopped Gangleri's core mid-test. The station side checks its own units again right before its first
change. That question is the only thing `--fresh` asks the other station: it does not verify it, deploy it or
run T2 on it.

**The commit it deploys** is saga's checkout HEAD, the one `--fresh` runs from. The station's greybeard-ale
checkout is moved to it, because the deploy copies from that checkout and the station cannot fetch saga (#32).
On 2026-11-30 a `--fresh` from 9c144fef refused `gale-roundtrip-start.path` and `gale-roundtrip.conf` as "not
tracked at greybeard-ale HEAD": nothing had moved Gangleri's checkout. So saga reads the station checkout's HEAD
over ssh, read only, and refuses (exit 2) when the map or either tool it sends differs from HEAD here, or when
the station's HEAD is not an ancestor of it (except for the public switch below). It then sends a bundle of HEAD from the station's HEAD with the
payload; nothing is sent when the station is there already. On the station, before step 1's dry run, the
checkout must be clean (no change to a tracked file) and still at the commit saga read. The bundle is fetched
into its object store, which writes only objects and `FETCH_HEAD`, and the dry run checks the deploy against
the commit being deployed: every mapped file must be tracked there, and what is copied is that commit's blob. A
file that runs from the checkout must still match the checkout's own commit (so the clean fast-forward makes it
the new commit's), and a file the new commit adds must not be in the working tree yet.

**First public deploy.** For an unpinned deploy from greybeard-ale-public, Saga can send a full bundle
when the old station HEAD belongs to main in the private `greybeard-ale.git` under the configured repo directory.
The station verifies that the two histories are unrelated. A dry run logs `PLAN switch`. After the staged
build and checks pass, the station copies any `third_party/melpe` into a unique directory under its Git
directory and verifies the copy by SHA256. It saves the old HEAD as `pre-public-main`, checks out the public
commit on `main` at the existing path, then restores and verifies MELPe as an untracked side-load. The log
names the retained backup. An existing backup branch or a different local main blocks the switch.
Subsequent deploys use the usual fast-forward checks.

**The core it deploys** is what is merged: the head of `feat/appliance-core` in saga's own phoenix_nest_mars
repository, `/opt/repos/phoenix_nest_mars.git` (`GALE_CORE_SAGA_REPO` names another). On 2026-11-30 Gangleri
ran the core at ebb2e76 after core PRs 12 and 14 had put `feat/appliance-core` at 393bf3f7. `--fresh` moved
only the greybeard-ale checkout, and no map built the core, so the binary stayed the one built by hand at
ebb2e76. The station's phoenix_nest_mars checkout now moves the same way greybeard-ale's does. Saga reads its
HEAD over ssh and refuses (exit 2) when saga has no such branch, or when the station's HEAD is not an
ancestor of the branch head (a station-only commit, or main's own commit). It sends a bundle of the branch from
the station's HEAD, or nothing when the station is there already. On the station the checkout must be clean and
still at the commit saga read. The bundle is fetched into its object store, and the checkout is fast-forwarded
after the build and checks pass. The map's `make` line builds the core. Har's `~/draws-pi-src`, a worktree of the same repository and the map's `draws` repo,
moves to the same branch head the same way, with the same refusals ("The DRAWS Pi", "The source").

**Extra checkouts.** Both maps track Saga's `main` for `~/greybeard-guide-agent` and
`~/mars-suite` from the matching repositories under `/opt/repos/`. Saga sends Git bundles to
both Har and Gangleri. Neither checkout needs a build. Dirty or diverged checkouts stop
the run, as does a missing guide agent. If the docs directory is absent, `--fresh` plans a
first clone of `mars-suite` from a full bundle after builds and checks pass. The `PLAN` lines show the targets
and any clone or restart even on `--dry-run`.

Before selecting the `mars-suite` commit, Saga fetches GitHub main into a temporary ref
and fast-forwards its bare main. If the fetch fails or Saga cannot fast-forward, the run
stops before sending the deployment. A dry run prints the planned fast-forward and previews
the current Saga main without contacting GitHub.

**On the station**, in order:

1. Refuses, changing nothing, when: the host is not the station; `sudo -n` is refused; the store is not
   mounted; more than one core process runs; core.argv differs from the running line beyond
   `--station` (launcher); the launcher would start under another call; an install's switch holds the lock;
   or the deploy's own dry run refuses.
2. Measures what must not change. This is the station records but the db-dir it replaces: the earlier db-dir
   backups under `core-backups/` (inode, size, mtime, by lstat; `tools/fresh_station.py` STATION_RECORDS names the
   records). Recordings and other working data in the store are not records: they get no check (Alex, 2026-12-10,
   ROADMAP "Landing order", "Guard the code"); the scanners' units (state, main pid, start); gale-key's state directory, the DUMMY LOAD
   marker included; and the 857Draws unit's gate (stat only).
3. Builds the target commits in temporary checkouts. Only after the builds and service checks pass does it
   fast-forward the station checkouts, including Har's `draws` worktree.
   It copies each setup file it will replace or move aside into
   `<store>/greybeard-ale/<station>/core-backups/<UTC>-fresh/setup/`, each verified by sha256.
4. Stops the core and checks no process holds a file in the db-dir.
5. Copies the db-dir to `core-backups/<UTC>-fresh/db-dir.copy` and verifies every entry by sha256. Only then
   does it rename the db-dir to `core-backups/<UTC>-fresh/db-dir`, and checks the moved tree. A copy that does
   not verify starts the old core again and stops (exit 1). It makes a new, empty db-dir.
6. Installs the checked build, then writes each bare file whose bytes, owner or mode differ, keeping the old one beside it as
   `.bak-fresh-<UTC>`. It renames each cleared file to `.bak-fresh-<UTC>` and, on Har, rewrites the unit's
   ExecStart. It sets each `key` line's setting that its file does not already hold, keeping the old file
   beside it as `.bak-fresh-<UTC>` with its owner and mode, and reads the setting back. Step 1 refuses when a
   `key` line's file is not there: `--fresh` never makes the station's own file. Nothing is deleted.
   When a bare file under `/etc/systemd/system` was written, systemd reads its units again. A bare mount unit it wrote
   (the RAM outbox's) is then remounted at its new options when it is mounted (`systemctl reload`; a tmpfs keeps what
   it holds), else enabled and started at once, before the key lines and before anything that writes in it restarts.
   It must read active (`MOUNT run-greybeard-tx.mount: ...`), or the run stops (exit 1).
7. Starts the core on the empty store under the station call. With the launcher's identity guard it uses
   the installer's new-station handshake (`switch.lock` held, `switch.run`, `new-station`). It checks the
   permit was taken, that there is exactly one identity for the call, and that the running command line is
   core.argv. When the guide agent moves or the docs are first cloned, it restarts the user unit
   `greybeard-guide-runner` once and checks that it is active. The runner discovers directories
   at startup, so later docs updates alone need no restart.
8. Loads `book.csv` through `book_import` and reads it back with `book_list`. It loads `core-channels.csv`
   (name, label, service and ports, no frequency) into the core's channel plan through `channel_put`, and
   reads it back with `channels_list` (core `docs/api.md` at ebb2e76, "The channel plan's other calls"). An
   empty plan refuses every send, as T3 found on 2026-11-30.
9. Restarts gale-rx and waits until the core reads the controller as answering. Then, where the station has them (Gangleri), it restarts gale-key's approver and
   gale-key, so they run the code the deploy installed and step 11 is written by it. gale-key resolves the
   controller's control group only at its start, so it comes after gale-rx. It waits until the core's `steps`
   has a DUMMY LOAD row. Their state directory is not touched.
   Then it restarts every other running unit whose files changed after its start. It reads the map's `unit`
   lines with verify's own check (`unit_check` in `tools/deploy_station.py`), so it restarts exactly what verify
   would name, here or on the Pi, and waits until each is active. The core is already running on the new build.
   It never starts a `job` unit or a unit that is not running. It restarts ale-scan only when its build or its launcher changed
   (`build/ale-scan`, or its `run` file `scripts/ale_scan_gangleri.sh`, changed after its start; Alex, 2026-12-01:
   "--fresh restarts it"; ROADMAP 4.1 rule 12 as amended; the launcher, Alex 2026-12-03), by the same route, and
   prints `scanner ale-scan.service: restarted: its build or launcher changed (...)` or `... not restarted`.
   That start skips its opening WWV block, so the scanner scans ALE at once (Alex, 2026-12-01: "Skip WWV on --fresh
   restart"): `--fresh` leaves the one-shot file `local/scan/wwv-defer-once` (30 minutes) in the checkout, and the
   scanner's launcher takes it at that start, removes it, and passes `--wwv-defer-mins 30`. No WWV block falls in
   those minutes; the plan's blocks keep their times after them, and no later start carries anything.
   Before that pass it turns WWV on for the scanner (ROADMAP.md, landing order item 9; on 2026-12-01 Alex had it turned
   off while the rest of the system was proofed): it removes `local/scan/wwv-off` from the scanner's checkout when an
   earlier `--fresh` wrote it, and the launcher then passes ale-scan no `--no-wwv`, so the plan's WWV blocks run. A
   `wwv-off` file with any other text is an operator's own: it stays, WWV stays off, and the run warns. It prints
   `scanner ale-scan.service: WWV turned on (...)`, `... WWV on already` or `... WWV stays off: ...`.
   After the pass it makes sure the scanner is scanning (Alex, 2026-12-01: "Make sure scanning's turned on"): it
   starts sdrplay where it is not running; it starts ale-scan where it is not running, and restarts it where this run
   turned WWV on or it does not read scanning, unless the pass just restarted it for its build or launcher. Each of
   those starts and restarts skips the opening WWV block, as the stale pass's does, so the scanner reads `scan` at
   once. Each is a line,
   `scanner ale-scan.service: started: ...`, `restarted: ...` or `left running: already scanning`. Then it reads the
   controller's `scan_status` until the scanner reads state `scan` (at most 60 s), and prints
   `PASS scanner ale-scan.service: scan_status reads state scan, plan <plan> (<services>), WWV on, clock <wwv|host>, <n> WWV blocks run`
   (`WWV on, no wwv_live` and a `WARNING` where the station has no `~/wwv-live/mbfcf6fa/build/wwv_live`: no block can run,
   and word times come from the host's clock); a scanner that
   does not read `scan` in that time fails the run (exit 1), naming the state it read. A start or restart of the
   scanner made here or for its build or launcher is on purpose and is no records breach, for sdrplay as well: the scanner's
   launcher stops sdrplay when it stops and starts it when it starts.
   Otherwise it leaves ale-scan and sdrplay alone. sdrplay with another changed file is a `WARNING` line, and so is
   the scanner when this step leaves it running with a changed file other than its build and launcher (the stale
   pass names only what those did, `not restarted for its build or launcher: ...`, so no warning goes stale when
   this step restarts it);
   verify names it until it is restarted. A unit that does not restart, or still runs
   from a changed file after its restart, stops the run (exit 1) with its name and the reason. The plain deploy
   still restarts nothing.
10. Sets `core-settings.conf`'s keys (the PTT line) through `settings_set`, and reads the line back with
    `keying_settings`. The core writes `keying.json` itself.
11. Confirms the DUMMY LOAD the way the kiosk's SETTINGS > STEPS > DUMMY LOAD does: the core's
    `step_prepare` and `step_confirm` on one connection, with the typed answer the controller's question
    gives. The controller writes it as root: gale-key's approver on Gangleri (`tools/gale_key.py`,
    `approve`), and on Har gale-rx's `unit_step_act`, which writes the 857Draws unit's gate. Then `steps`
    must read it ok. Alex ruled this on 2026-11-30, for `--fresh` only. T3 still only reads it.
    Then ALE ANSWER, the same way: the core's step for each service the `ale_answer` row names, read back from
    `steps`. Where the row does not apply, its reason is logged and the run passes: on Har, a `gale-rx.conf`
    without `draws-ssh-hold = yes`. With it, which the map's key line sets, Har's row applies and is walked. A row that says `ale-link is not set in gale-rx.conf` on a station whose map sets it fails the
    run (exit 1): the controller does not read what step 6 wrote.
12. Measures again. The records hold when: the db-dir's copy and the moved db-dir match; no earlier
    db-dir backup is gone, replaced or shorter; and the scanners' units and gale-key's state are as measured, except a scanner
    started or restarted on purpose in step 9 (with sdrplay, which its launcher cycles), and the DUMMY LOAD marker and
    key log that step 11 writes. A breach is a `RECORDS BREACH` line in the log, and it fails the run: the station
    side says `FAILED records` and exits 1, so T2 is not run. Nothing is undone or deleted. A store file that its own writer replaces by rename on a timer is not a
    breach but a `RECORDS note` with the reason: `health/health.json`, which ale-health rewrites every 5 minutes
    (`tools/ale_health.py`, `ale-health.timer`), so a run across a 5-minute mark sees it replaced.

It never clears the DUMMY LOAD, never touches ale-scan but to restart it when its build or launcher changed, never touches
the RSP2's sdrplay, and never undoes a step.
A failure names the step and the backup.

### The RAM outbox

Issue #98, ruled by Alex on 2026-12-02: *"Outgoing audio only"*. Every outgoing burst is written and read in
`/run/greybeard/tx`, a tmpfs, never on a disk (`docs/gale-tx.md`, "Outgoing audio in RAM"). Recordings stay on the
disk.

- **The mount is a bare file,** `ram/run-greybeard-tx.mount` in each station's folder, which the map's bare line puts
  at `/etc/systemd/system/run-greybeard-tx.mount`. Its `size=` and its owner's `uid=` and `gid=` (numbers: the
  kernel's tmpfs takes no name) are station values. The map's `enable system run-greybeard-tx.mount` keeps it on at
  boot, and verify names it when it is not enabled and active.
- **The checks on saga** (`fresh_station.py` `tx_mount_problems`): `What=tmpfs`, `Type=tmpfs`,
  `Where=/run/greybeard/tx`, `size=` 16M to 256M (`TX_RAM_MIN_MB`, `TX_RAM_MAX_MB`), `mode=0700`, a numeric `uid=` and
  `gid=` (not root), `nosuid`, `nodev`, `noexec`, and `WantedBy=multi-user.target`. Gangleri's `gale-key.conf` must
  name the RAM outbox as its `outbox` and a folder in it as its `keyed-dir` (`gale_key_tx_problems`). Each refusal is
  exit 2, before anything is sent, and names no value.
- **What else the maps place:** the drop-in `deploy/units/greybeard-tx.conf` (`RequiresMountsFor=/run/greybeard/tx`)
  beside gale-rx.service and, on Gangleri, gale-key.service; the Appendix A transmitter's units, whose `--spool` is
  `/run/greybeard/tx/appa-tx/spool.wav` and which need the mount too; gale-rx.conf's `appa-tx-spool` (both) and
  `unit-spool` (Har) by key lines.
- **The order in a `--fresh`.** Step 5 installs the new units and drop-ins. Step 6 writes `gale-key.conf` and the mount.
  It starts the mount. Step 9 restarts gale-rx, gale-key and the transmitter. Between steps 6 and 9 a
  running gale-rx reads the new `outbox` from `gale-key.conf`, and it is there already. The running gale-key still
  holds its old host file until step 9 restarts it. It keys a burst from the new outbox as it keys any order's WAV
  (an absolute path, read once and hashed). Because the burst is not in its own outbox, it writes no `BURST.key.json`
  beside it, and the controller takes the result from gale-key's reply as usual.

### The 5066 node address

Each station's STANAG 5066 node has an address in each service it runs ARQ in: every worked table that transmits and
lists the `ale` waveform, since the node rides an ALE link (`docs/station-controller.md`, "The 5066 node"). Alex,
2026-12-01: the address is set in the bare files only, one value per station per service, because a MARS address plan
may assign them later.

- **Where.** `identity/<service>/own_5066_address.txt`, beside `own_address.txt` in the station's bare folder. The map's
  bare line puts it at `~/greybeard-ale/local/<service>/own_5066_address.txt`, where gale-rx reads it.
- **The format.** One value line: `0x` and 1 to 7 hex digits, a 28-bit node address (STANAG 5066 Annex A,
  A.2.2.28.1). 0 and `0x0FFFFFFF` (all stations) are refused. `#` starts a comment. For example, `0x0000101`, made up
  from the test range the node's own docs use.
- **The peer map is built, never typed.** `--fresh` builds each station's `peer/<service>/peer_5066_addresses.txt`
  from every self address of the other station in that service (MIL-STD-188-141B §A.4.3.2). Each
  `ALE-ADDRESS 0xADDRESS` row maps one self address to the same peer node. The book call comes first
  for MAIN when it belongs to that identity. The identity file still determines the send address.
  The bare line puts the map at `~/greybeard-ale/local/<service>/peer_5066_addresses.txt`. A `peer/` file in the
  bare folder itself is refused (exit 2). So the value is typed once, in its own station's file.
- **The checks.** On saga, `--fresh` refuses (exit 2) a value that does not parse. An empty file passes `--fresh`'s
  checks, and T2 then fails: after `agent_walk.py t2`, `--fresh` and `fresh_station.py t2` check from the bare files
  that every service a station runs ARQ in has a value, and that no two stations share one. The comparison always
  covers both stations' bare files, also on a one-station `--fresh`. Each `FAIL` names the station and the service,
  never a value.
- **Never printed.** The values are masked by role (`<station service 5066 address>`) in every log and summary, and
  gale-rx keeps them out of its log and its `status`.

**Test values, until the MARS address plan.** The two stations' files hold made-up test values from the node docs'
test range, one per station and different, each file marked as a test value by its comment line. They are part of the
harness: `--fresh` deploys them, and choice 6 runs with no one setting an address by hand. When the MARS address plan
assigns the real addresses, they replace the test values in the same two files, `identity/amateur/own_5066_address.txt`
in `har/` and `gangleri/` under `~/.local/share/greybeard-ale/station-bare-files/` on saga (and a file per service for
any other service that runs ARQ). Nothing else changes.

## The station's time

Alex, 2026-12-01: *"Time sync, to be done before the next choice 6. Har and Gangleri are on plain NTP. The station Pi
should be disciplined by gpsd with PPS, and both stations should take their time from it."* Two plain NTP clocks can
disagree by tens of ms, which is the size of the question a timestamp on each station has to answer (did one station's
clear-channel grant come while the other's burst was on the air).

- **The Pi** runs gpsd on the DRAWS GNSS (NMEA and `/dev/pps0`) and chrony with the PPS refclock selected
  (`config/chrony-draws.conf`, a copy line). It serves the station LAN from a bare file, `pi/chrony-allow.conf`, placed
  at `pi:/etc/chrony/conf.d/station-lan.conf`. The file holds one `allow` line for the station /24, which is a station
  value.
- **Each station** runs chrony with the Pi as its preferred server. Its bare file `chrony/timesync.conf` is placed at
  `/etc/chrony/conf.d/greybeard-timesync.conf` and holds one `server <the Pi> iburst prefer` line. The `pool` lines in
  chrony.conf stay as the fallback.
- **`package chrony`.** The stations came on systemd-timesyncd. In its step 0, before the backup and before the core
  stops, `--fresh` runs `apt-get install -y chrony` through `sudo -n` when dpkg does not have it. That install removes
  systemd-timesyncd. It prints `chrony: installed` or `chrony: present`. A failed install fails the run (exit 1) with
  apt-get's exit and last words, and nothing else changes. Deploy and verify never install anything.
- **A bare line on a remote.** `bare pi:PATH BARE-PATH USER:GROUP MODE` is written by `--fresh` only, through the
  remote's `sudo -n python3 -I -c` route, and the old file is kept beside it there as `.bak-fresh-<UTC>`. Its content
  never comes back to Har: whether to write is decided by its sha256, read there through `sudo -n`, and nothing records
  it. Verify stats it there and never hashes it. The manifest records it by name. A bare line on a remote never carries
  `core.argv`.
- **Restarts.** `unit system chrony.service /etc/chrony/conf.d/greybeard-timesync.conf` on both maps, and
  `unit system pi:chrony.service` with the Pi's two chrony files on Har's map, put chrony in `--fresh` step 9's stale
  pass. A file that changed after chrony started restarts it, here or on the Pi, and verify names it until then.
- **T2** (`agent_walk.py`, check `timesync`, on each station, read only) reads `chronyc -n -c tracking` and
  `sources`, and `sudo -n chronyc ntpdata` for the preferred server. chrony's selected source must be the one server
  that file marks `prefer`. That server must report stratum 1 with reference `PPS`, and both the offset to it and the
  system clock's error must be within 1 ms (`TIMESYNC_BOUND_S`). Otherwise T2 fails, naming the source (the Pi,
  another source, or none) and the offset. No address is ever printed. A station without chrony, with chrony not
  active, or without a single preferred server fails at once. Otherwise the check reads again every 4 s for up to
  60 s, so a chrony that `--fresh` has just restarted can select the Pi.
- **The bound.** The Pi holds UTC to about 0.1 us on PPS. NTP across the LAN errs by at most half the path asymmetry,
  which is under half the 0.26 ms round trip measured from Har to the Pi. A locked station therefore sits within tens
  of us. 141B sends 8 ms tones at 125 baud, and its words take Tw 130.67 ms, each sent as Trw 392 ms (Table A-XV). A
  1 ms bound keeps two stations within 2 ms of each other: a quarter of one tone, and well inside the tens of ms
  between two plain NTP clocks.
- **The first run.** The Pi's allow file is on Har's map, so the Pi serves no one until `--fresh har` has run once.
  Until then, Gangleri's T2 fails `timesync` with "the Pi is not selected".

## What the maps leave out

- Data a service reads and writes: the data store, the word logs, the LQA database, the
  recordings, and the private schedule files beside `gale-rx.conf` (they hold frequencies).
- The scanner's plan files under `local/scan/` (frequencies).
- Symlinks as links: `/usr/local/bin/gale-key` and Har's `/opt/gale/kiosk` are followed, and the
  files they reach are mapped.
- System packages: python3, chromium, cage, the SDRplay service. One exception: Gangleri's node
  for the round trip is the deploy's own runtime ("The deploy-owned runtime"), because
  Playwright 1.65.1 needs Node 20 and the stations run noble's 18.19.1 (Tyr's read-only check,
  2026-11-30).

## References

[1] A. Pennington, `ROADMAP.md`, greybeard-ale, record "2026-11-30 08:59Z", rule 3. Repository:
greybeard-ale, Alex Pennington, GPL-3.0-or-later, saga `/opt/repos/greybeard-ale.git`, mirror
https://github.com/Alex-Pennington/greybeard-ale.

[2] A. Pennington, "Gangleri's gale-key runs an installed copy, not the checkout," greybeard-ale
issue 34, GitHub. [Online]. Available: https://github.com/Alex-Pennington/greybeard-ale/issues/34
