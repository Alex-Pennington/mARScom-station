# Programs: the old deploy maps against scripts/install.sh

Source of the old side: `deploy/stations/gangleri.map.example` and `har.map.example` (`make`, `build`, `copy`,
`unit`, `key` lines). No standard governs an installer.

## Programs

| Old deploy built | Installer | Needed by |
|---|---|---|
| appliance-core (and appliance-cli) | stage 4 | every step |
| web screen | stage 5 | every step |
| ale-rx, ale-link, s5066-node, appc_rx, appc_tx | stage 9, `install_modems.sh` | receive, ALE, 5066 |
| m110a_rx, m110d_rx, m110d_tx, m110a_tx, modem_tx_wav, m110_lan, m110a_tx_file | stage 9, `install_modems.sh` | modem steps |
| ale3g-gen, ale3g-decode | stage 9, `install_modems.sh`, beside ale-link | T6 RLSU step |
| ale-engine, ale-scan | stage 9, `install_receiver.sh` | receiver, scan steps |
| rsp2-record | not installed | No T6 step or station service. `tools/eng_direct.py`, `eng_takeover.py`, `iq_leak.py` and `sdr_input.py` name it (engineering choices). |
| gale_melpe_stream | stage 9, only with `--melpe-source DIR` (the operator's own copy) | The voice step skips the MELPe profiles without it, and the run says that they are absent. The source is private and is never in this repository. |

With [`--rtlsdr`](install-from-scratch.md#stage-9-with-an-rtl-sdr), stage 9 installs
`librtlsdr-dev`, `librtlsdr0` and `rtl-sdr` and builds the scanner without SDRplay.
The existing scanner, engine, LQA and catch-up units run as the station user.
The scanner waits for a matching USB device and starts with `--source rtlsdr`.
The standard launcher controls WWV clock synchronization for both receiver types.
The receiver's `scripts/rtlsdr.enabled` file selects `plans/amateur/hfn-rtlsdr` when the
launcher or controller builds the default amateur scan set. Custom service tables stay intact.

## Units and settings of the old deploy

| Old | Needed by | State |
|---|---|---|
| `ale-lqa.service` (link-quality database) | `tools/lqa_service_leg.py` restarts it (LQA by service step) | stage 9, with the receiver: it follows the word log. The run adds `terminal-dir` to the core's settings, so that the core reads each service's database; an operator's value is kept |
| `ale-catchup` service and timer | Station service. Words and captures that went to `local/fallback` while the store was down: the engine and the scanner move them at their start only (`store_catchup.py` in `ale_engine_station.sh` and `ale_scan_alpha.sh`), and the core reads the store alone | stage 9, with the receiver, every 10 min |
| `gale-appa-tx*.service`; `gale-rx.conf` keys `s5066-node`, `s5066-air`, `appa-tx-spool` | 5066 ARQ on the radio (RLSU step, ARQ modes) | stage 9, on a station with its radio side: `gale-appa-tx.service` installed, **not enabled and not started** (the choice that makes the station ready to transmit enables it with `gale-key`). The lock check of stage 10 covers it |
| `gale-rx.conf` keys `defer-lag-s`, `scanner-lag-file`; scan-lag drop-in | Station service: a **decode** waits while the scanner trails its radio (nothing about transmit) | stage 9, with a receiver and the radio side; the lag file is in `ale-scan.service` itself |
| `gale-rx.service.d/60-greybeard-payload-tx.conf` | Names `m110d_tx` and `appc_tx` for the payload transmitters | not necessary: the drop-in set `GALE_M110D_TX` and `GALE_APPC_TX` to the station's own build folder. `tools/gale_tx.py` takes `~/.local/lib/greybeard-ale/rx-sched/bin/` for both by default, and `install_modems.sh` puts them there; on a USB transmitter `radio_install.py` also sets both in `gale-rx.service` |
| guide runner (`greybeard-guide-runner.service`, GUIDE's Ask) | No T6 step: no walk in the web repository's `e2e-roundtrip` sends `help_ask` | not installed. The old deploy did not install it either: each map has only its `repo` line, and `--fresh` restarted a runner that was there when its checkout moved (`needs_runner_restart`, `tools/fresh_station.py`). The runner is a private repository and runs a signed-in `claude`, so this public installer cannot give it. Without it Ask answers that it is not reachable |
| `ale-health` | No. Replaced by `marscom-health.timer` | replaced |
| `gale-roundtrip*` units, `gale-roundtrip.env` | T3 is walked from saga on installed stations | replaced |
| kiosk walk relay, `gale-kiosk-state` | The screen is reached through an SSH tunnel on installed stations | replaced |
| engineering kiosk drop-ins (`50-greybeard-eng.conf`) | Engineering choices only | not installed |
| `gps-pps`, idle CPU sample, chrony settings | Stage 9 | installed |
| Pi programs (`draws-*` on the 857Draws unit) | Har transmits through them | not installed: `install.sh` never changes the Pi |

## `gale-rx.conf`, key by key

The old side: the `key` lines of the station maps, `scripts/install_rx_sched.sh` (`scu17-serial`) and
`tools/radio_install.py`.

| Key | Old value | Installer: source of the value, or why it is not necessary |
|---|---|---|
| `radio` | not set | `none` on a station with no radio (stage 8); removed when the radio side is installed |
| `scu17-serial` | CAT port's USB serial | `radio_install.py`, from the CAT port (USB transmitter) |
| `draws-ssh-hold` | `yes` | `station_radio.py` `head_conf` (transmitter on a Pi) |
| `unit-spool` | RAM outbox `unit-tx` | `station_radio.py` `head_conf` (transmitter on a Pi) |
| `audio-card` | unit environment | `station_radio.py` `head_conf` on a Pi; the unit's environment on USB |
| `core-unit` | not set by a map | `station_radio.py`, the message core's unit |
| `ale-link` | built `ale-link` | stage 9, the built `ale-link` |
| `audio-source` | the station's own file | stage 9, the RTP stream of a USB transmitter, unless the operator set one |
| `live-socket` | default off | stage 9, for the live decoders |
| `s5066-node` | built `s5066-node` | stage 9, the built `s5066-node` |
| `s5066-air` | `radio` | stage 9, `radio` |
| `appa-tx-spool` | `/run/greybeard/tx/appa-tx/spool.wav` | stage 9: the same where the station has the RAM outbox, else `/run/gale-appa-tx/spool.wav` (also RAM) |
| `appa-tx` | default `127.0.0.1:3400` | the same default; the unit takes its port from this key |
| `defer-lag-s` | `30` | stage 9, `30`, with a receiver |
| `scanner-lag-file` | the station user's runtime folder, `ale-scan.lag.json` | stage 9, the same, with a receiver |
| `recorded-decode-worker` | the station's own line (`no` in the test fixture) | not set: the default is `no` |
| `recorded-decode-services` | the station's own line | not necessary with no worker |

Every value that a person set in the file is kept: stage 9 adds a key only where it is absent.

## Settings that the old `gale-rx` units gave in their environment

These are not in `gale-rx.conf`. The installer's units do not give them, so `gale-rx` takes its default.
No step of this comparison shows that a T6 step needs one; that is **not proven** either way.

| Setting of the old units | Default without it |
|---|---|
| `GALE_RX_PREFLIGHT=yes` | no start check |
| `GALE_RX_BACKGROUND_UNITS=yes` | off |
| `GALE_RX_DECODE_CPU_QUOTA=150%`, `GALE_RX_DEFER_LOAD=5.5` (one station) | no quota, no deferral on load |
| `GALE_RX_SCHEDULE_HOST=local`, `GALE_RX_SCHEDULE_PATH` (one station) | the host name in `tools/gale_rx.py` |
| `GALE_RX_CORE_PORT` (one station) | empty (the tuner stays as it is) |
