# Station characterization template

The templated step 0 characterization of an alpha tester's station, in the engineering kiosk. It follows the alpha
onboarding roadmap (greybeard-marscomap `docs/alpha-onboarding-roadmap.md`): radio bandpass testing, and step 0 in
three groups (the PC with nothing keyed; the radio read only; the radio keyed into the dummy load under the owner's
grant and supervision). Each tester's station reuses it.

## The files

- `profile.schema.json`: a station's known facts. Every value is `unknown` until it is known. Nothing is assumed.
- `checklist.json`: each roadmap item, in the roadmap's order, mapped to the engineering kiosk choice
  (`scripts/test-menu.sh eN`) or the script that measures it today, with the profile fields each part needs and
  what makes it not applicable, or leaves it with no script, for a given profile.
- `results.schema.json`: a station's results, one row per item (status, result values, date, script, commit), and extras: runs no item holds, which the export leaves out (an older record scan's ALE scan; it is now the checklist row `ale_scan`).
- `export.schema.json`: the document `export` writes for the marscom.app site.

## A station's instance

A station's instance is private. It lives outside the repo, under
`~/.local/share/greybeard-ale/private/stations/<label>/` (mode 0700, files 0600). In the repo a station is only
its anonymous label, for example `alpha-01`. Its call, name, address, frequencies and serials never go in the
repo.

```
python3 -I tools/station_char.py new LABEL               # profile all unknown, results all not run
python3 -I tools/station_char.py set LABEL FIELD VALUE   # one known fact, e.g. receiver.kind rtl-sdr
python3 -I tools/station_char.py plan LABEL              # what applies, what is blocked and on what
python3 -I tools/station_char.py show LABEL
python3 -I tools/station_char.py export LABEL [--out DIR]
python3 -I tools/station_char.py export LABEL --public --out DIR   # the repo's copy: no call
```

`plan` and `show` print labels only. `export` writes `<CALL>-<YYYYMMDDTHHMMZ>.json` into the instance directory
(or `--out DIR`), mode 0600, and prints its path and sha256. It never overwrites an export: a new run is a new
file. The export carries the call, so keep it private. `export --public` writes the copy for the repo instead:
`<LABEL>-<YYYYMMDDTHHMMZ>.json`, with `call` null. The reference stations' copies live under
`results/station-characterization/<label>/`.

## Recording results

Nobody types a result. `record` fills rows of `results.json` from a script's own output, and takes no status and
no value from the command line.

```
python3 -I tools/station_char.py record LABEL pc               # runs e1 here, on the station measured
python3 -I tools/station_char.py record LABEL pc --from FILE   # reads a step0-pc.json an e1 run wrote elsewhere
python3 -I tools/station_char.py record LABEL pc --ssh         # runs e1 on a tester station over ssh, from saga
```

`pc` is the PC group: it fills `headroom`, `time`, `sound_card_clock` and `devices` from one `step0-pc.json`, the
report `tools/m4_measure.py pc` writes. Without `--from`, it runs the PC checks, `scripts/m4_measure.sh --pc`,
on this host, with `--out` in a scratch directory inside the instance, and
removes the scratch afterwards. The command is fixed in the tool (`PC_COMMAND`), not read from the menu: the kiosk's e1 runs the
same script inside the take-over (`tools/eng_direct.py e1`), and its menu text may change. The exit code must be 0 or 1, and 1 exactly when the report's overall is FAIL.
With `--from`, there is no exit code, so the report's overall must follow from its rows. Anything else records
nothing.

With `--ssh`, saga runs e1 on a tester station over plain ssh and scp, as the engineering kiosk reaches its own
stations, and the record gates it exactly as a run here. The station is the profile's `access.ssh_host`
(`set LABEL access.ssh_host NAME`): a `Host` alias in saga's own ssh config, never an address. That entry, with the
jump over the tester VPN, lives outside the repo. Every ssh and scp runs with `BatchMode=yes`, as the station's own
user; nothing runs as root and e1 keys nothing. The steps:

1. `ssh NAME` makes a private scratch directory in the station's home (`mktemp -d ~/gale-e1.XXXXXX`).
2. `scp` copies `scripts/m4_measure.sh` and `tools/m4_measure.py` with every `tools/` module it imports into it.
3. `ssh NAME` runs e1 there, with `--out` in the scratch.
4. `scp` copies `step0-pc.json` back into a scratch directory inside the instance, and `record` reads it.
5. `ssh NAME` removes the station's scratch, whatever happened before. If that fails, nothing is recorded.

| Row | Read from the report | Status |
|---|---|---|
| `headroom` | `rows.headroom`: samples, CPUs, CPUs busy (mean, peak), package temperature max, memory used and total; where the report has them, `rows.platform` (CPU, board, architecture, logical CPUs, CPU max clock in GHz), `rows.temperature` (now), `rows.throttling` (a Raspberry Pi's flags) and `rows.storage` (root and data store free and total, GiB) | fail if any fails; pass if all pass (a SKIP, such as no vcgencmd, is left out) |
| `time` | `rows.time` (clock synchronized) and `rows.gps_pps` (GPS time: none fitted, or its verdict, timing and offsets) | fail if either fails; pass if the clock passes and GPS passes or none is fitted |
| `sound_card_clock` | `rows.sound_card`: rate error and standard error in ppm, clean blocks, runs, seconds heard, the limit | the row's own verdict |
| `devices` | `rows.devices`: each device label present or missing, and the baseline | the row's own verdict |

A verdict of PASS is `pass` and FAIL is `fail`. Anything else (NOT MEASURED) is `not run`, with the script's
reason as a `why` result. `blocked` and `not applicable` are never recorded: `export` derives them from the plan.
Each value is a string, and a number keeps at most two decimals and none from 1000 up, so that no value has the
shape marscom.app's aggregation check holds as a frequency. A value that looks like a frequency, a serial or a call, or that holds the profile's
call or a private free-text field, is dropped, and `record` prints the label of each value it dropped. The date is
the run's UTC date. The script is the kiosk choice and its command. The commit is this checkout's (with `--ssh`, at the
files it copied), or `unknown` with `--from`.

### A reference station: `record LABEL eng --ssh`

Gangleri and Har run the engineering kiosk themselves (`scripts/test-menu.sh eN`), and each run leaves its record on
the station. `record eng --ssh` reads them over one ssh at the profile's `access.ssh_host`, as the station's user,
and writes nothing there:

- every job dir's `result.json` under `~/greybeard-ale/local/eng/<UTC>/`, with the `iq_leak.json` and `step0-pc.json`
  beside it;
- the lines of step0_keyed's results files, `~/.local/share/greybeard-ale/step0/*.jsonl` (`eng-direct.jsonl` and
  the per-step files);
- the checkout's reflog, for the commit HEAD was at when each run ran.

A run is a record with a choice, a status and a time. Records without them (the per-step files' older lines) are
skipped and counted. The latest run of each choice fills the rows the checklist maps that choice to. e1 fills its
four PC rows from its `step0-pc.json`, as `record pc` reads one. `ok` is `pass`, `red` is `fail`, `refused` stays
`refused`. A row of two choices fails when one fails, else passes when one passes. A row it fills is replaced whole.
Each result's label is led by its choice: its status, its figures and audio offsets, and the reason of a run that did
not pass, through the same screen as `pc`. The date is the run's, the script is the kiosk choice and its command, and
the commit is the station checkout's HEAD at the run's time, or `unknown`. The export shows a `refused` row as the
plan gives it, with the refusal in its results, as the site's statuses have no `refused`.

`--leak-from ALIAS` also reads the station whose RSP2 recorded this one's e15 leak (#133, `tools/eng_pair.py`: Har
keys, Gangleri records). Only its e15 leak records are taken there, and they stand for e8's part of `tx_bandpass`.
On the recording station's own record they are skipped.

```
python3 -I tools/station_char.py record gangleri eng --ssh
python3 -I tools/station_char.py record har eng --ssh --leak-from gangleri
```

### A tester station's radio: `record LABEL walk --ssh`

A tester station has no take-over, so e2 and e12 cannot reach its radio. Where its CAT is a USB cable
(`cat.interface` `radio-usb` or `usb-serial`), the checklist puts the walk (issue #169) in their place. The walk
needs the profile's `cat.port`, `ptt.port` (the PTT port's `/dev/serial/by-id/` path), `sound_card.device` (the
ALSA device aplay plays the transmit audio on), `ptt.method` and `radio.data_file`. `--ptt-port` and
`--audio-device` override the profile's values. The two HF frequencies come on stdin, and nothing prints or records
them.

```
python3 -I tools/station_char.py record alpha-01 walk --ssh < two-frequencies
```

Before any ssh, the checklist's `radio_cat` and `keyed` conditions must apply to the profile. The second frequency,
the one keyed, must also be inside the data segments of the Step 0 service table in `plans/services`
(`services.key_refusal`). Then `tools/radio_walk.py`, the tools it imports and the radio's data file go by scp to a
`mktemp` scratch in the station's home, and the walk runs there with its job on stdin:

1. identify: the radio answers CAT at its data file's address, and its frequency and mode read back
   (`radio_identify.check_cat`).
2. DIG is set and read back on each frequency.
3. e9's tone is keyed into the dummy load on the second frequency, through the engineering kiosk's own key
   (`eng_gates.Gangleri.send`) on the PTT port `gale_key.PttPort.open` holds.
4. The saved dial is set again in DIG and read back. This step always runs once anything was set.

The station needs pyserial, numpy and aplay; without them the walk refuses with exit 2. The walk fills
`radio_identify` (identify, DIG and restore), and fills `ptt` when the key ran. The station's scratch is removed
whatever happened. The exit code is the walk's: 0 passed, 1 a step failed, 5 PTT off not confirmed, and 2 refused
with nothing recorded.

Apart from `record --ssh`, `record eng --ssh` and `record walk --ssh`, the tool reaches no station. It reads this template, `scripts/test-menu.sh` and the private instance.
