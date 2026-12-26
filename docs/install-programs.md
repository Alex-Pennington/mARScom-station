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
| gale_melpe_stream | not installed | Private side-load (MELPe). The voice step skips the MELPe profiles without it. |

## Units and settings the old deploy had and the installer does not

| Old | Used by T6 or a station service | State |
|---|---|---|
| `ale-lqa.service` (link-quality database) | Yes: `tools/lqa_service_leg.py` restarts it (LQA by service step) | GAP |
| `gale-appa-tx*.service`; `gale-rx.conf` keys `s5066-node`, `s5066-air`, `appa-tx-spool` | Yes: 5066 ARQ on the radio (RLSU step, ARQ modes). `tools/radio_install.py` sets none of these keys | GAP |
| `gale-rx.conf` keys `defer-lag-s`, `scanner-lag-file`; scan-lag drop-in | Station service: transmit deferral on scanner lag | GAP |
| `gale-rx.service.d/60-greybeard-payload-tx.conf` | Not proven either way | GAP |
| `ale-catchup` service and timer | No T6 step names it. Moves records to the store (station service) | not installed |
| `ale-health` | No. Replaced by `marscom-health.timer` | replaced |
| `gale-roundtrip*` units, `gale-roundtrip.env` | T3 is walked from saga on installed stations | replaced |
| kiosk walk relay, `gale-kiosk-state` | The screen is reached through an SSH tunnel on installed stations | replaced |
| engineering kiosk drop-ins (`50-greybeard-eng.conf`) | Engineering choices only | not installed |
| `gps-pps`, idle CPU sample, chrony settings | Stage 9 | installed |
| Pi programs (`draws-*` on the 857Draws unit) | Har transmits through them | not installed: `install.sh` never changes the Pi |
| guide runner (`greybeard-guide-agent`) | No T6 step names it | not installed |
