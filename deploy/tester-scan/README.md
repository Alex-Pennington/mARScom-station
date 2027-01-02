# The tester's long-running scanner and page

A receive-only tester station scans HFN, logs all the time, and shows its owner what it is doing on a
page he opens from his home network. Its receiver is the one its profile names: an `icom-pcr` radio (the
IC-PCR2500, receive-only and set-only) through `ale-scan --source cat-audio` (issue #172, route (b)), or
else an RTL-SDR through `ale-scan --source rtlsdr`. When a profile names both, the radio wins.
Alex, 2026-12-08: *"right now we are testing. so let's test the scanner."* Use
`deploy/tester-card/` for a Raspberry Pi or `deploy/tester-pc/` for an x86-64 PC.
Alex, 2026-12-05: *"leave his pi scanning and logging on hfn"*, and *"offer him a browser on
127.0.0.1 and we will show him what we want there"*. Alex, 2026-12-07: *"open up the log page on the
tester's Pi to his LAN so he can see it; his Pi is headless."*

## On the station

Everything is in `~/ale-scan/` of the station's `marscom` user:

- `ale-scan`: the scanner built for the station's CPU and runtime.
- `receiver.conf`: mode 0600, written by `install` over ssh's stdin. `source`, `name`, `plan` and `plan_sets`,
  and for the radio `data_file`, `cat_port` and `audio_device`: the profile's `cat.port` and
  `sound_card.device`, which go nowhere else. `plan_sets` counts the plan's channels by set, labels and counts
  only, as `install` and `status` print it: `9 HFN + 6 TAS NVIS SOUTH = 15 channels, 2 ch/s`. `marking CUI`
  only when the plan carries the station's extra scan groups (below).
- For an RTL-SDR, `hfn-rtlsdr`: the plan, `plans/amateur/hfn-rtlsdr`.
- For the radio:
  - `hfn-pcr`, the plan: the RTL plan's channels within the driver's HF range (`radio_drivers.FREQ_RANGE_HZ`),
    made an audio receiver's by `tools/merge_plan.py --audio-receiver` as the walk's route (b) makes it. It
    keeps 2 channels per second (Td 500 ms). `install` refuses it when the data file's CAT p95 and settle
    leave under one word (Trw 392 ms) in Td.
  - A station's extra scan groups, opt-in per station. The profile's `scan.extra_qrg_file` (a `.qrg` on saga,
    outside git), `scan.extra_qrg_groups` (its scan group labels, comma-separated) and `scan.extra_qrg_service`
    (the service the channels are) add those groups' channels to `hfn-pcr` after the HFN channels, read with
    `tools/qrg_plan.py`'s parser and kept to the driver's HF range. Each is on a `chan` line of that service,
    labelled from its group's label, so ale-scan tags its words with that service. The scan rate stays 2
    channels per second, so a cycle is channels / 2 s. `install` refuses a label the `.qrg` does not hold, a
    group with no channel in range, the HFN plan's own service, and the fields set in part. The plan, with
    these frequencies, goes only to the station over ssh's stdin, and nothing on saga writes it to a file.
    A `.qrg`'s channels are CUI (`tools/qrg_plan.py`; `docs/integration-plan.md`, "Rules that hold in every
    stage"), so a plan with extra scan groups turns marking on: `receiver.conf` gets `marking CUI` (see Marking
    below). A station with no extra scan group has no marking line and nothing marked.
  - `radio_cat.py` and the modules it imports (`radio_drivers.py`, `cat_guard.py`, `radio_mode.py`).
  - The radio's data file (`pcr2500.json`).
- `run.sh`: the runner. Cron starts it at boot. It holds `run.lock`, so only one copy runs. Before each
  start it reads `receiver.conf` (no line of it runs as shell) and logs `run.sh: receiver NAME`. For an
  RTL-SDR, or when there is no `receiver.conf`, it runs `ale-scan --source rtlsdr --plan hfn-rtlsdr`. For
  the radio it runs `ale-scan --source cat-audio --plan hfn-pcr --data-file pcr2500.json --cat-port PORT
  --audio-device DEVICE --cat-helper ./radio_cat.py`. ale-scan starts `radio_cat.py`, which sends the
  radio only its family's allow-listed commands, and `arecord`. Nothing keys. A `receiver.conf` it cannot
  use is logged and tried again in 30 s. It appends ale-scan's output to `ale-scan.log`, and restarts it
  30 s after it exits. Under the same lock it runs the page, restarted 10 s after it stops. It runs as
  its own process group, and every process it starts holds `run.lock`. A TERM ends them all, waits for
  ale-scan, its arecord and its CAT helper to exit (below), and logs `run.sh: stopped`.
- `rotate_log.py`: the log writer, Python standard library only. It rotates the active log before
  writing past 50 MiB and keeps one previous generation in `ale-scan.log.1`. It carries the latest
  runner status, ale-scan's source line and its newest minute line into the new log, so the page can
  still show when scanning started and whether it is listening. When marking is on, every log it
  writes starts with the `CUI` banner line (see Marking below).
- `view.py`: the page, Python standard library only.

ale-scan also writes `local/wwv/` under `~/ale-scan/`, but only when it is given `--wwv-live`, which
`run.sh` never passes. The files the scanner writes on the station are `ale-scan.log` (its own lines, its
words and run.sh's lines), `ale-scan.log.1` and `view.log` (the page's own output).

## Marking

The station's logs and its local page say CUI when its plan carries extra scan groups (Alex,
2026-12-08). Marking is on when `receiver.conf` has the line `marking CUI`; `install` writes it, and
nothing else turns it on.

- `install` writes `hfn-pcr` (the plan, which holds the `.qrg`'s frequencies) and `receiver.conf` with
  `# CUI` as their first line. It is a comment: ale-scan's plan parser skips a line that starts with `#`,
  and run.sh's `receiver.conf` readers, `view.py` and `status` read only their own keys.

- `run.sh` reads the line once at its start. Its first line to the log writer is the banner, `CUI` on
  its own, and `view.log` starts with the same line each time the page starts.
- `rotate_log.py` takes that first line as marking on. It writes the banner at the top of a new or empty
  `ale-scan.log`, puts it at the top of an `ale-scan.log` or `ale-scan.log.1` that lacks it (the file is
  rewritten beside itself and renamed over it), and writes it first in every log a rotation starts. A
  banner already at the top is not written again.
- `view.py` shows the CUI banner at the very top and the very bottom of the page.
- `status` prints `marking CUI`.

The banner follows the CUI Program's banner marking (32 CFR 2002.20(b); the NARA CUI Marking Handbook):
`CUI` on its own, centred and bold, at the top and the bottom. The repo had no banner of its own to follow.

## The page

From any machine on the tester's home network, open `http://<the Pi's LAN address>:8731/` or
`http://<hostname>.local:8731/`. On the Pi itself, open `http://127.0.0.1:8731/`. `view.py` takes no
arguments. Port 8731 is not used by any greybeard-ale or gale-web service: `git grep -w 8731` finds it
only in numbers in `third_party/m110-modem/extern/codec2` data, and nothing under `apps/`, `deploy/`,
`scripts/`, `tools/`, `tests/` or `docs/` uses an 87xx port.

- It listens on `0.0.0.0:8731`, every IPv4 address of the station, so a new DHCP lease on the LAN
  needs no restart.
- It serves only clients on loopback (`127.0.0.0/8`), a private LAN (`10.0.0.0/8`, `172.16.0.0/12`,
  `192.168.0.0/16`) or link-local (`169.254.0.0/16`). Every other client, including the `marscom`
  WireGuard tunnel's `100.64.0.0/10`, has its connection closed before its request is read.
- The `Host` header must be `<name>:8731`, where `<name>` is `127.0.0.1`, `localhost`, the station's
  hostname, `<hostname>.local`, or one of the station's own IPv4 addresses (case-insensitive). The
  hostname and the addresses (from `/proc/net/fib_trie`) are read again on every request. Any other
  `Host` gets 404, which keeps a page from another site out through DNS rebinding.

It serves `GET /` and `GET /healthz` (`ok`), and 404 for anything else. The page has no forms, no script and nothing
loaded from elsewhere. A meta refresh reloads it every 10 s. It shows:

- a red banner at the top, "NOT LISTENING", whenever the scanner is not listening, saying why in plain
  words and since when (issue #177; Alex, 2026-12-08: "it should have failed loudly"): run.sh has not
  started it, it is stopped, ale-scan exited and run.sh is starting it again, ale-scan logged an `ERROR`
  line (the audio stopped), or, on the IC-PCR2500, its minute line is missing or older than 2 minutes
  (none at all is allowed for the first 2 minutes of a run, unless that run follows a failure);
- a CUI banner at the very top and the very bottom, centred and bold, when marking is on (above);
- "Your station is scanning HFN and TAS NVIS SOUTH", naming the set labels of `receiver.conf`'s `plan_sets`
  line (labels only; HFN when there is no `receiver.conf`; no label when the line is missing or unreadable),
  when run.sh's newest line is `ale-scan starting` and the scanner is listening, "Your station's scanner is running but not listening" when it is not, else "Your station's
  scanner is stopped", and the time of that line;
- the receiver in use, from `receiver.conf`'s `name` line (an RTL-SDR when there is none). The page reads
  only the `name`, `plan_sets` and `marking` lines of `receiver.conf`;
- the newest line ale-scan wrote about WWV or the clock;
- the log's last 40 lines from the current run's start (run.sh's newest `ale-scan starting` and the
  `receiver NAME` line before it), HTML-escaped, so an earlier receiver's errors are not shown as current.
  On the IC-PCR2500, ale-scan writes one line a minute with its UTC time (visits, the visit interval p50
  and max, the visits held, words), so the view shows the scan moving.

`tools/tester_scan.py status` reads the same rule on the station (view.py's `listening_line`) and prints
`listening yes`, or `listening no: <why>, since <UTC>` and exits 3. It prints no log line.

run.sh's log writer, rotating the log, starts the new one with run.sh's newest line, ale-scan's source
line and its newest minute line, so the page judges a new log as it judged the old.

A stop (TERM or INT to run.sh) waits until ale-scan, its arecord and its CAT helper have exited, at most
8 s, and kills any left, so a start that follows finds the sound card free. Then it logs `stopped`.

## Scanner builds

| Target `uname -m` | Build command | Default output |
| --- | --- | --- |
| `aarch64` | `tools/build_pi_scan.sh` | `.t/pi-scan/ale-scan` |
| `x86_64` | `tools/build_x86_scan.sh` | `.t/x86-scan/ale-scan` |

For x86-64, build in a Debian 11 or Ubuntu 20.04 environment with a C++17
toolchain, Make, CMake, binutils and `librtlsdr-dev`. The target needs
`librtlsdr.so.0` and its distribution dependencies. The check requires
glibc 2.31 or earlier in the scanner's ELF requirements and confirms that
the builder's runtime resolves the shared libraries. To recheck a built
binary, run `tools/build_x86_scan.sh --check-only` in the build environment.

Set `GALE_PI_OUT` or `GALE_X86_OUT` to an absolute build output directory
when the default does not apply. Both install and scan recording use a
read-only SSH architecture probe. If the expected binary is absent or
its ELF architecture differs, the command refuses before changing the
remote scanner.

## From saga

    python3 -I tools/tester_scan.py install [--dry-run] LABEL
    python3 -I tools/tester_scan.py status LABEL
    python3 -I tools/tester_scan.py stop LABEL
    python3 -I tools/tester_scan.py start LABEL

The station is the profile's `access.ssh_host`, read from its private instance by
`tools/station_char.py`'s own loader. `install --dry-run` makes only the read-only architecture probe and
prints what it would copy and write. `install` stops a running scanner, copies the scanner files, writes
the plan and `receiver.conf`, sets
one crontab line, `@reboot $HOME/ale-scan/run.sh >/dev/null 2>&1`, and starts `run.sh`. `stop` ends
every process that holds `run.lock`: ale-scan's CAT helper and `arecord` hold it too. `status` names the
receiver, says whether the scanner is listening (`listening no: <why>, since <UTC>` exits 3), and prints
no log line, because the log holds calls.

`station_char.py record LABEL rx --ssh` and `record LABEL scan --ssh` need the dongle. They stop the
scanner first when it runs, start it again afterwards whatever happens, and say both in their output.

Tests: `tests/test_tester_scan.py`.
