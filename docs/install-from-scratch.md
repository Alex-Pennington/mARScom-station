# Install a station from a stock Linux Mint 22.3 computer

For local installation and later edits, follow [Install or edit a station](operator-setup.md).
Use the Station checkout for your release. If you need a source checkout, install Git
and clone the branch or tag supplied for that release.

```sh
git clone --branch RELEASE https://github.com/Alex-Pennington/mARScom-station.git
cd mARScom-station
scripts/install.sh --guided
```

Replace `RELEASE` with the supplied name. Keep the checkout in place.

This page records each step the code needs between a stock Linux Mint 22.3 computer and a working
station. It is the base for one install script. The script is `S:scripts/install.sh` (section 7).
It installs the message core, the web screen, the station controller with no radio, the records
folder, the station health and the time source.

The script is proven on disposable computers in GitHub Actions. Everything outside its
stages comes from reading the code only.

## How to read the references

| Short name | Repository |
| --- | --- |
| `S:` | mARScom-station (this repository) |
| `I:` | mARScom (the index) |
| `A:` | mARScom-apps |
| `W:` | mARScom-web |
| `U:` | mARScom-audit |
| `B:` | greybeard-ale-public, the station base commit that `I:station-tree.py:37` pins |
| `C:` | phoenix_nest_mars, the core base commit that `I:station-tree.py:38` pins |

A reference is `repository:file:line`.

## Summary

- `S:scripts/install.sh` installs the message core, the web screen and the station controller on a
  new computer with no radio. The controller refuses every request that would key, tune or transmit.
- No installer starts from an empty computer for the radio side.
- The message core, the web screen and the station controller run with no radio hardware.
- Parts that a station needs exist only as private files on one build machine.

## 1. What installers exist

| Installer | What it assumes is already there | What it installs |
| --- | --- | --- |
| `S:scripts/deploy_station.sh --fresh` (`S:tools/fresh_station.py`) | See below. | See below. |
| `S:scripts/deploy_station.sh` (deploy only) | The host name equals the map's station name. Checkouts and a private map. (`S:scripts/deploy_station.sh:20-26`) | Copies built and checkout files to their running paths. Restarts nothing. |
| `S:tools/radio_install.py` | A station user with `sudo -n`. `python3-serial`, `python3-numpy`, `python3-scipy` (`:624`, `:688`). A USB CAT radio and a USB sound card. | Radio table, radio data file, udev port rule, gale-key and gale-rx units, state directories, group `gale-ptt` (`:765-789`). Enables. Starts nothing. |
| `S:scripts/install_gale_key.sh` | The same Python packages (`:38-39`). An SCU-17 interface, with its serial number (`:21-23`). | gale-key, its approver, udev rules, group `gale-ptt` (`:44-70`). |
| `S:scripts/install_rx_sched.sh` | The checkout. CMake, a C++ compiler, numpy and scipy (`:31-32`, `:302`). | Builds the decoders and the 110A writer. Installs gale-rx and a user unit (`:9-33`). |
| `S:scripts/install_scan_unit.sh` | A deployed checkout on an SSH host. A scanner launcher that is not in any public repository (`:249`). | Scanner, engine, link-quality, health and catch-up user units. |
| `A:appliance/packaging/install.sh` | CMake, a C++ compiler, the development libraries. | Builds, tests and installs the core for one user. User unit and settings file. No root. |
| `B:scripts/install_core.sh` | SSH to the host, `sudo -n`, a phoenix_nest_mars checkout with `--core-ref`, and a station identity (`:145-156`, `:193-205`). | The core as a system unit. No web files (`:28-29`). |
| `B:scripts/install_gale_kiosk.sh` | A running core with `--web-port 4101`. Linux Mint's own chromium (`:55-56`). | Kiosk user, `cage chromium libpam-systemd`, web files, kiosk units, boot target `multi-user.target` (`:190`, `:715`, `:921`). |
| `B:scripts/install_gps_unit.sh` | SSH to the host. The user is in `dialout` (`:62-66`). | The GPS PPS reader user unit. |
| `B:scripts/store_first_run.sh` | One specific disk. The model and serial number are fixed in the code (`:59`). | Formats and mounts the records store. |
| `S:examples/scripts/become_alpha.sh` | A fresh Mint 22.3, a prepared USB stick with a saved system image, fixed computer and disk identifiers. | A copy of one existing station. Receive only. |
| `S:examples/scripts/station_build_voror.sh` | A second machine that drives it over SSH, private SDRplay files, private checkouts. | Packages, SDRplay, SoapySDR, scanner and GPS. Receive only. |
| `B:deploy/tester-pc/marscom-setup.sh.in` | A PC for an alpha tester. | Remote access for testing and SDR dongle support. It does not install a station. |

`B:image/mkosi.conf` builds an Ubuntu 24.04 factory image. It is not a Mint install.

### Run order that the code implies

1. Assemble the source tree (`I:prepare-suite.sh`).
2. Build and install the core.
3. Install web files and the kiosk.
4. Run `radio_install.py --build`. `--build` calls `install_rx_sched.sh` (`S:tools/radio_install.py:803`).
5. Install the scanner units.
6. Install the GPS unit.

No script runs this order.

### What `--fresh` does

`--fresh` runs from the build machine and reaches the station over SSH (`S:tools/fresh_station.py:5-10`).

It needs all of these first:

- A station that is one of two fixed names (`S:tools/fresh_station.py:60`).
- Private operator files: maps, `station_private/config.json` and units (`S:tools/station_files.py:11-41`).
  The public repository holds only examples of them.
- Private "bare files" with the station's values (`S:tools/fresh_station.py:59`, `:691`).
- A published source pair (`S:tools/suite_release.py`), with checkouts already on the station at the base or target commit.
- The core already installed and running as a unit, with its data directory (`:1889-1912`).
- A mounted records store (`B:docs/deploy-station.md`, "A fresh station").
- `sudo -n` (`:1883`).

It does these things:

- Moves existing checkouts, builds, and copies the mapped files.
- Installs `chrony` when it is missing (`:2642`). This is the only package it installs.
- Writes the bare files, mounts the RAM outbox and enables the mapped units.
- Backs up the core data directory and starts the core on an empty one (`:2451`).
- Loads the address book and channel plan.
- **Confirms the DUMMY LOAD step by itself. It grants ALE ANSWER only when the core is not in EMCON** (`:2803-2837`).
  Each start of the core is in EMCON, and the run never releases it.

It does not do these things:

- Create the user or groups.
- Install other packages, the SDRplay API, SoapySDR, the browser or the kiosk user.
- Format or mount the store.
- Create the units that the map marks as the station's own: core unit and launcher, kiosk units,
  scanner units, GPS unit, gale-key units and `gale-rx.conf` (`local` lines in `S:deploy/stations/*.map.example`).
- Clone the main checkouts.

A new install script must not copy the last `--fresh` behaviour. The script must leave transmission locked.

## 2. Ordered steps from stock Mint to a working station

Status: **A** = a public script does it now. **M** = manual now. **X** = missing for a new user.

Radio column: **none** = works without radio hardware. **R** = radio. **SDR** = SDR receiver.
**GPS** = GPS hardware. **T** = tuner.

### 2.1 Base system

| # | Step | Status | How, and where the code needs it | Check | Radio |
| --- | --- | --- | --- | --- | --- |
| 1 | Linux Mint 22.3 x86_64, network, an account with sudo | M | OS install. `S:examples/scripts/station_build_voror.sh` expects this. | `/etc/os-release` | none |
| 2 | `sudo -n` for the station user | M | `radio_install.py`, core and kiosk installers refuse without it (`B:scripts/install_core.sh:147`). | `sudo -n true` | none |
| 3 | Mask ModemManager before a radio is plugged in. Its probe can key a transmitter. | A | `S:scripts/install.sh` does it, as does `S:examples/scripts/become_alpha.sh`. The udev rules ignore radio ports only (`S:tools/udev/99-greybeard-scu17.rules`). | `systemctl is-enabled ModemManager` says `masked` | R |
| 4 | Build packages: `git build-essential cmake pkg-config python3 libsqlite3-dev libssl-dev zlib1g-dev libexpat1-dev` | A | `S:scripts/install.sh` does it. `A:appliance/CMakeLists.txt:21-25`; `S:tools/remote_t1_host.sh:8-9`. | `dpkg-query -W` | none |
| 5 | Runtime packages: `python3-numpy python3-scipy python3-serial alsa-utils acl codec2 libsndfile1` | A | `S:scripts/install.sh` does it. numpy and scipy build every burst (`S:scripts/install_rx_sched.sh:302`). serial drives CAT (`S:tools/radio_install.py:624`). `arecord` records (`S:tools/gale_rx.py:2822`). `setfacl` is in the udev rule (`S:tools/udev/99-greybeard-scu17-ports.rules`). `c2enc` and `c2dec` are for voice. `libsndfile1` writes FLAC recordings (`S:tools/gale_flac.py`). | `dpkg-query -W`, `python3 -I -c 'import numpy, scipy, serial'` | none |
| 6 | Web build tools: `nodejs npm` | A | `S:scripts/install.sh` does it. `W:package.json` build line. Mint's base ships Node 18. `B:docs/deploy-station.md` says the build works on 18. `W:README.md` asks for Node 24 and npm 11. The browser tests need Node 20 or later. On the Mint 22.3 image, Node 18.19 and npm 9.2 build the web screen. npm warns that the browser test packages want a newer Node. | `node --version` | none |
| 7 | Add the station user to `dialout` | M | `B:scripts/install_gps_unit.sh:62-66`. A new login is needed. | `id -nG` | R, GPS |
| 8 | Turn on linger for the station user | A | `S:scripts/install.sh` does it. User units must run with nobody logged in (`A:appliance/docs/quick-start.md`, "Start it"). | `loginctl show-user` shows `Linger=yes` | none |
| 9 | Group `gale-ptt`, with no members | A | `S:scripts/install.sh` does it, as do `S:tools/radio_install.py` and `S:scripts/install_gale_key.sh`. | `getent group gale-ptt` | R |
| 10 | Group for the radio sound card, and keep desktop audio off the card | M | Rules exist for one interface only (`S:tools/udev/71-greybeard-scu17-audio.rules`, `S:tools/wireplumber/`). `radio_install.py` uses `audio` by default. | No session holds the card | R |

### 2.2 Records store

| # | Step | Status | How, and where the code needs it | Check | Radio |
| --- | --- | --- | --- | --- | --- |
| 11 | A records store mounted at `/srv/greybeard-store`, `noexec` | A | `S:scripts/install.sh` stage 9: a mounted records disk is used as it is. With none, a folder on the internal disk. | `findmnt /srv/greybeard-store` | R, SDR |
| 12 | Store folders for this host, owned by the station user | A | `S:scripts/install.sh` stage 9 makes the missing ones. | gale-rx `store-probe` | R, SDR |

### 2.3 Sources

| # | Step | Status | How, and where the code needs it | Check | Radio |
| --- | --- | --- | --- | --- | --- |
| 13 | Clone the index, then fetch the pinned child repositories | A | `S:scripts/install.sh` does it. `I:prepare-suite.sh:13-16`, `I:station-pins.txt`. | Each HEAD equals its pin | none |
| 14 | Clone the two public base repositories | M | `I:prepare-suite.sh:6-12` takes two local clones. | The base commits exist | none |
| 15 | Assemble the station tree and the core tree | A | `I:prepare-suite.sh`, `I:station-tree.py`. Needs Git, Python 3.12 and Node (`I:README.md`). | `check-candidate.py` passes | none |

### 2.4 Third-party parts

| # | Step | Status | How, and where the code needs it | Check | Radio |
| --- | --- | --- | --- | --- | --- |
| 16 | SDRplay API 3.15 from SDRplay. The operator reads and accepts the licence. The API must not be redistributed (`B:docs/terminal-plan.md:385`). | M | `U:harness/CMakeLists.txt:52-53`. `radio_install.py` only detects it (`S:tools/radio_install.py:202`). | `libsdrplay_api.so` is found | SDR |
| 17 | `sdrplay.service` and the SDRplay udev rule | M | The vendor installer supplies them. The scanner starts the service when it needs it (`S:examples/scripts/ale_scan_alpha.sh`). | `systemctl cat sdrplay` | SDR |
| 18 | Two kernel settings for the SDR (a free-memory floor and a USB buffer size) | X | Copied from a private machine (`S:examples/scripts/station_build_voror.sh:132-138`). The values are not in a public repository. | `sysctl` | SDR |
| 19 | `librtlsdr-dev`, for an RTL-SDR in place of SDRplay | A | `scripts/install.sh --rtlsdr`. | CMake finds librtlsdr | SDR |
| 20 | MELPe source, side-loaded by eligible members | M | Private. Every build works without it: the maps build it only when it is present (`S:examples/deploy/stations/alpha.map:32`). Never commit it. | Voice status | R |

SoapySDR is not needed by the current code. The old station scripts install SoapySDRPlay3, but no
current source file uses it.

### 2.5 Build

| # | Step | Status | How, and where the code needs it | Check | Radio |
| --- | --- | --- | --- | --- | --- |
| 21 | Build the message core | A | `A:appliance/packaging/install.sh` (`cmake`, `ctest`, `cmake --install`). Core sources: `A:assemble.py` or the assembled tree. The script is `packaging/install.sh` in that output. | `ctest` passes, `appliance-core --check` | none |
| 22 | Build the web screen: `npm ci && npm run build` | A | `S:scripts/install.sh` does it. `W:package.json`. The kiosk installer also does it, but only after the core runs. | `dist/index.html` exists | none |
| 23 | Build the decoders and the 110A writer | A | `S:scripts/install.sh` stage 9 (`S:scripts/install_modems.sh`). | Binaries in the `bin/` directory | none |
| 24 | Build the other station programs | A | `S:scripts/install.sh` stage 9: scanner and engine (with SDRplay or RTL-SDR), ALE link and 5066 node (`S:scripts/install_modems.sh`). The RSP2 recorder and the 3G ALE programs are manual. | Targets exist | none |

### 2.6 Core and screen

| # | Step | Status | How, and where the code needs it | Check | Radio |
| --- | --- | --- | --- | --- | --- |
| 25 | Core settings file and user unit | A | `A:appliance/packaging/install.sh`. It keeps an existing settings file. | `appliance-core --config FILE --check` | none |
| 26 | Core as a hardened system unit | A | `B:scripts/install_core.sh` over SSH to the same host. Needs a station identity first. Use this or step 25, not both (`:154`). | `systemctl is-active appliance-core` | none |
| 27 | Add `web-port`, `web-root`, `link = controller` and a captures directory to the settings | A | `S:scripts/install.sh` does it. `A:appliance/src/main.cpp:1007-1012`. | `--check` says ready | none |
| 28 | Put the web files in the web root | A | `S:scripts/install.sh` does it. Default `/opt/gale/web` (`A:appliance/src/main.cpp:272`). Another directory works. | HTTP 200 on port 4101 | none |
| 29 | Give the station call | M | The first start shows a setup form on the web screen (`A:appliance/src/main.cpp:933-965`). Or `appliance-cli setup CALL`. | `appliance-cli status` | none |
| 30 | Service tables in `/etc/greybeard-ale/services`, root-owned | A | `S:scripts/install.sh` installs the public `amateur` table and keeps a table that is there. Sends stay refused until the operator gives the service's own address (step 33). | `appliance-core --check-services DIR` | R |
| 31 | Channel tables in `/etc/greybeard-ale/channels`, root-owned | A | `S:scripts/install.sh` installs the public `amateur` table. The operator must still check the channels against the licence. | gale-rx start log | R, SDR |
| 32 | Channel plan and address book in the core | M | Operator forms on the screen (`A:appliance/forms/`). `--fresh` loads them from private files. | `channels_list`, `book_list` | none |
| 33 | Identity file for each service (own address) | M | `keying.identity_file` in the service table. Operator value. | gale-key accepts the service | R |
| 34 | STANAG 5066 node address and peer list | M | Operator values. `--fresh` builds the peer list from private files. | Node start log | R |
| 35 | Kiosk user, `cage chromium libpam-systemd`, kiosk units | A | `S:scripts/install.sh --screen monitor` does it on the station, without SSH (section 7). The old installer is `B:scripts/install_gale_kiosk.sh`. | The screen shows on tty1 | none |

### 2.7 Radio side

| # | Step | Status | How, and where the code needs it | Check | Radio |
| --- | --- | --- | --- | --- | --- |
| 36 | Radio menu settings: CAT rate, data port, PTT switch | M | The radio data file holds the CAT rate (`S:plans/radios/`). `S:docs/gale-tx.md` holds the procedure. | A CAT read answers | R |
| 37 | Radio table, radio data file, port udev rule | A | `S:tools/radio_install.py:773-774`. It needs `--radio` and `--ptt-line`. | `radio_install.py --dry-run` | R |
| 38 | gale-key, approver and gale-rx units, state directories | A | `S:tools/radio_install.py:777-789`. | `systemctl is-enabled` | R |
| 39 | `gale-rx.conf` with the interface's USB serial number | A | `S:tools/radio_install.py` writes it, and removes `radio = none`. `gale_rx.py run` refuses without the value when a radio is configured. From unit tests only. | `gale_rx.py preflight` | R |
| 40 | RAM outbox mount for transmit audio | X | A private mount file. It is optional with the default outbox. | `findmnt /run/greybeard/tx` | R |
| 41 | LDG tuner daemon and its unit | X | `S:tools/ldg_tuner.py` exists. No unit and no installer. | Tuner socket exists | T |
| 42 | Transmit steps: dummy load, PTT, on air | M | By design. A person confirms each one (`S:docs/gale-tx.md`). No install script may do this. | Markers in `/var/lib/gale-key` | R |

### 2.8 Receive chain

| # | Step | Status | How, and where the code needs it | Check | Radio |
| --- | --- | --- | --- | --- | --- |
| 43 | Scanner launcher and unit | X | `S:scripts/install_scan_unit.sh:249` starts a launcher that is not public. Only `S:examples/scripts/ale_scan_alpha.sh` is. | `scan_status` reads scanning | SDR |
| 44 | Engine, link-quality, health and catch-up units | X | The same installer writes them, so it stops with step 43. | Units are active | SDR |

### 2.9 Time, network and health

| # | Step | Status | How, and where the code needs it | Check | Radio |
| --- | --- | --- | --- | --- | --- |
| 45 | `chrony` | A | `S:scripts/install.sh` stage 9. It removes systemd-timesyncd. | `chronyc tracking` | none |
| 46 | Time source setting | A | `S:scripts/install.sh` stage 9 takes a local time server from the operator's values. Internet pools are the fallback. | `chronyc sources` | GPS |
| 47 | GPS PPS board firmware | M | `S:firmware/gps_pps_r4/`. An Arduino UNO R4. | Serial output | GPS |
| 48 | GPS PPS reader unit | A | `S:scripts/install.sh` stage 9. | `systemctl --user is-active gps-pps` | GPS |
| 49 | WWV time decoder | M | A separate public repository, `phoenix-wwv`. Optional. The scanner runs without it. | `wwv_live` exists | SDR |
| 50 | Firewall | M | The core and the web screen listen on this computer only (`A:appliance/src/web_server.cpp:424-430`). A station needs no inbound rule. NFS is only for an extra compute machine. | `ss -ltn` | none |
| 51 | Health sample timer | A | `S:scripts/install.sh` stage 9, for the idle CPU notice. | `systemctl --user is-active greybeard-health.timer` | none |

### 2.10 Proof

| # | Step | Status | How, and where the code needs it | Check | Radio |
| --- | --- | --- | --- | --- | --- |
| 52 | A record of what was installed, and a check of it | A | `S:scripts/install.sh` writes it; `--verify` compares. | `scripts/install.sh --verify` | none |

### Count

| Status | Steps | Numbers |
| --- | --- | --- |
| A, automatic | 28 | 3-6, 8, 9, 11-13, 15, 21-23, 25-28, 30, 31, 35, 37-39, 45, 46, 48, 51, 52 |
| M, manual | 19 | 1, 2, 7, 10, 14, 16, 17, 19, 20, 24, 29, 32-34, 36, 42, 47, 49, 50 |
| X, missing | 5 | 18, 40, 41, 43, 44 |

"A" means a script does the step. It does not mean one command does the steps in order.

## 3. How stations differ

### The two existing station types

| Part | Station with an FT-897D by SCU-17 and an SDR | Station with an FT-857D by a DRAWS Raspberry Pi |
| --- | --- | --- |
| Radio control and keying | gale-key on this computer, PTT on the interface's second port | The Pi keys the radio. This computer orders it over SSH (driver `draws-unit`, `S:examples/plans/radios-bravo.json`) |
| Audio | USB sound card on this computer | The Pi streams audio to an ALSA loopback here |
| Installer | `radio_install.py` (with the gap in step 39) | None. `radio_install.py` builds only the `gale-rx` driver (`S:tools/radio_install.py:302`) |
| Extra computer | None | A Raspberry Pi 4. Packages `git sox alsa-utils libhamlib-utils gpsd gpsd-clients pps-tools chrony rsync`, user `draws`, directories, units, `asound.conf`, boot settings (`C:stations/draws-pi/CHECKLIST.md`) |
| This computer also needs | The port and sound rules | `snd-aloop` module files, a network buffer sysctl, `draws-rtprecv.service`, `draws-send`, `draws-pull`, `draws-chanload`, the Pi's login and host key (`C:stations/draws-pi/CHECKLIST.md`, steps 22 and 24; `S:examples/deploy/stations/bravo.map`) |
| Time | A GPS PPS board or network time | The Pi has GPS and serves time |
| Data file tested for transmit | Yes (`S:plans/radios/ft897d.json`) | No (`S:plans/radios/ft857d.json`) |
| SDR receiver | SDRplay | SDRplay in the map's table |

The Pi side is manual now. Its checklist has addresses and names of one station in it. A new user
must change them.

### What a third, unknown station needs

1. A radio data file in `S:plans/radios/`. Eight models exist. `radio_install.py --list` shows which can transmit. A family is offered transmit only when one of its files was tested.
2. A USB CAT port and a USB sound card. Ports are found when there is one device (`S:docs/radio-install.md`).
3. A PTT method and `--ptt-line`.
4. A receive-only row for a radio with no transmit test.
5. An SDR, if wanted. SDRplay by API. RTL-SDR needs `librtlsdr`; `radio_install.py` adds no table row for it.
6. An antenna and tuner setting in the radio table.
7. Its own call, addresses, services and channels.
8. No second station. `--fresh` expects one: it builds the address book and test peer from the other station's files (`S:tools/fresh_station.py:1051`).

### Station settings and where the operator gives them

| Setting | File | How the operator gives it now |
| --- | --- | --- |
| Call | Core data directory | Web setup form, or `appliance-cli setup CALL` |
| Core settings | `appliance.conf` | Text editor |
| Services | `/etc/greybeard-ale/services/*.json` | Copy by hand |
| Channels | `/etc/greybeard-ale/channels/*.json` | Copy and edit by hand |
| Radios and antennas | `/etc/greybeard-ale/radios.json` | `radio_install.py` |
| PTT line | `gale-key.conf`, and the core setting `ptt-line` | `--ptt-line`, and the screen. They must agree. |
| Interface serial number | `gale-rx.conf` | `radio_install.py` writes it (step 39) |
| Own address and 5066 address | `local/<service>/` | Text editor |
| Address book, channel plan | Core database | Screen forms |

## 4. Dependencies on our own machines or private data

Each row is a fault for a new user.

| Fault | Where |
| --- | --- |
| `--fresh` accepts two fixed host names only | `S:tools/fresh_station.py:60` |
| Station maps, unit files and `station_private/config.json` are private. The public tree holds examples. | `S:tools/station_files.py:11-41` |
| Station values are kept as private files on the build machine | `S:tools/fresh_station.py:59` |
| Deploy needs bare Git repositories on the build machine | `S:tools/fresh_station.py:167`, `:3027`, `:3130` |
| Deploy refuses a commit that is not on the build machine's main branch | `S:tools/fresh_station.py:287` |
| The default schedule host is one of our station names | `S:tools/gale_rx.py:243` |
| One behaviour depends on a station name | `S:tools/gale_rx.py:8502` |
| Test and engineering tools take only our two station names | `S:tools/eng_direct.py:719`, `S:tools/leg_stop.py:13`, `S:tools/mode_table.py:23` |
| The scanner installer names a launcher that is not public, and an overflow machine of ours | `S:scripts/install_scan_unit.sh:39`, `:249` |
| The store formatter is fixed to one disk | `B:scripts/store_first_run.sh:59` |
| SDR kernel settings and the SDRplay copy come from a private machine | `S:examples/scripts/station_build_voror.sh:132-150` |
| The legacy stage script holds fixed LAN addresses | `B:scripts/station_setup.sh` |
| Repository documents point to `docs/deploy-station.md`, which is only in the base repository | `S:scripts/deploy_station.sh:5` |

## 5. Design for one install script

### Owner

mARScom-station. It owns the controller, the radio installer and deployment.

### Rules

- One command, run on the station itself. No SSH and no second machine.
- Stages in a fixed order. Each stage ends with one check. A failed check stops the script.
- Safe to run again. A stage first tests its check, and skips work that is done.
- `--dry-run` changes nothing. It prints each command and each file it would write. It does not clone, download or build.
- One log for each run that is not a dry run, under `~/.local/state/marscom-install/`. It holds each step, command and result. It holds no call, address, key or frequency.
- It never overwrites station records: the core data directory, `/srv/greybeard-store`, `/var/lib/gale-key`. It stops when it finds data that it does not expect.
- It never downloads or accepts a licence for the SDRplay API.
- Transmission stays locked at the end. It writes no step marker, calls no `step_confirm`, grants no ALE answer and starts no keying service.
- Reuse the existing scripts. New code only joins them and checks them.

### Stages

| Stage | Work | Check to pass | Reuse |
| --- | --- | --- | --- |
| 0 Preflight | Mint 22.3 or Ubuntu 24.04, x86_64, sudo (it can ask for a password), free disk space, existing station data | All true, or stop with the reason | New |
| 1 Quiet the computer | Mask ModemManager. No desktop at start, unused services off | `masked`, `multi-user.target`, units not enabled | The step in `become_alpha.sh`; the rest is new |
| 2 Packages | apt, the lists in steps 4-6 | Each package installed | New |
| 3 Sources | Fetch the index pins | Each HEAD equals its pin | `prepare-suite.sh` logic |
| 4 Core | Assemble and install | `ctest` passes | `A:assemble.py`, `A:appliance/packaging/install.sh` |
| 5 Web | Build | `check-offline.mjs` passes | `npm run build` |
| 6 Service | Settings, linger, start | Unit active, API `status` ok, HTTP 200 | `appliance-core --check` |
| 7 Station screen (option) | Kiosk on tty1 | Unit active, chromium connected to the core for 2 s without a break | `W:kiosk/` and the unit of `install_gale_kiosk.sh --image-root` |
| 8 Radio (option) | Assemble the full tree, tables, units, decoders | `radio_install.py --dry-run` shows no change | `radio_install.py --build`, after step 39 is fixed |
| 9 Receiver (option) | Choose SDRplay or `--rtlsdr` for the scanner units | `scan_status` reads scanning | `install_scan_unit.sh`, after step 43 is fixed |
| 10 Lock | Read only | No keying unit active. No `DUMMY_LOAD_CONFIRMED`, `PTT_CONFIRMED` or `ON_AIR_ENABLED` marker | New |

Stage 10 runs at the end of every run, also when an option is skipped. Stage 0 reads what could
transmit: gale-key's markers and their content, standing grants, ready and on-air, the key units, EMCON,
and on a Pi the `tx-enabled` file where the Pi answers. A marker, a step, a grant or that file means the
station was set up to transmit. Stage 10 then passes while nothing is new or looser than at the start,
nothing is keyed and no unknown keying unit runs, and it says that the run did not change the setup.
Otherwise, and when the state at the start cannot be read, stage 10 is the strict check. This holds for
`--stage 10` too. `--verify` compares files and units only and has no lock check.

### Smallest first version: no radio hardware

It runs stages 0 to 6 and 10.

- It needs only four public repositories: apps, network, contracts and web.
- `python3 A:assemble.py <network> <contracts> <new directory>` makes the core source. It needs no base repository.
- The web build uses only the web checkout (`W:README.md`).
- Settings: `link = controller`, an empty captures directory, `web-port = 4101`, `web-root` = the built `dist`, and no `station` line.
- It installs no service tables, no controller, no gale-key and no tools that key. So every send is refused.
- The operator opens `http://127.0.0.1:4101/` and gives the call in the setup form.

This list is the first version. The script now also runs the first part of stage 8: the controller
with no radio. The screen then has a controller that answers and reports no radio.

### Can the software run that way today?

**Core and web screen: yes. The workflow `S:.github/workflows/install.yml` runs them.**

- `--link controller` needs a captures directory and a socket path only. It does not need the socket to answer when it starts (`A:appliance/src/main.cpp:1007-1040`). `--check` says frames stay written until the controller serves them (`:827`).
- The screen starts before the call is set (`A:appliance/src/main.cpp:933-965`).
- The screen reports that no radio receives (`A:appliance/src/station_view.cpp:2801`).
- `W:verification/RESULTS.md` records browser tests on a real core with "synthetic stations and no radio", with refusal of protected actions without a controller.
- The index workflows build the core on `ubuntu-24.04` (`I:.github/workflows/`).

Not verified: the exact screen text for "not connected" on each page.

**Station controller: yes, with `radio = none`** (`S:docs/station-controller.md`, "No radio"). With a
radio configured it still stops without an interface serial number and a named sound card.

## 6. Test without our computers

Use GitHub Actions on `ubuntu-24.04`. It is the base of Mint 22.3.

The job:

1. Run `--dry-run`. Compare the file system and package list before and after. They must be equal.
2. Run stages 0 to 6 and 10 with the hardware stages off.
3. Check: unit active, API `status` ok, HTTP 200 and the setup form in a headless browser.
4. Set a made-up test call. Check that a send is refused.
5. Run the script again. Nothing must change.
6. Put a marked file in the data directory. Run again. The file must not change.
7. Run `radio_install.py --root` and `install_gale_key.sh --root` against a fake root (test options in both).

What this can prove: package names on the Ubuntu base, source pins, builds, services, the web screen, dry run, second run, and record protection.

What it cannot prove:

- Mint's own `chromium` package and the kiosk. The kiosk installer refuses other chromium builds (`B:scripts/install_gale_kiosk.sh:539-544`), and Ubuntu ships chromium as a snap.
- Mint's desktop, display manager and audio session.
- udev rules, USB names, ModemManager behaviour, sound cards, PTT lines.
- SDR, GPS, tuner, timing and anything on air.
- A boot with linger. This needs a virtual machine that restarts.

A container proves less. It has no systemd and no udev by default. Use it for packages and builds only.

For Mint itself, a virtual machine made from the official Mint 22.3 image is the closest test. It still has no radio.

## 7. The install script

First get the program. A new Linux Mint has no `git`:

```sh
sudo apt install -y git
git clone https://github.com/Alex-Pennington/mARScom-station.git
cd mARScom-station
```

```sh
scripts/install.sh --dry-run    # print each command and file; change nothing
scripts/install.sh
scripts/install.sh --station-files DIR    # also set your own values (section 8)
scripts/install.sh --station-files DIR --peer-station-files OTHER    # and build the 5066 peer map
```

`--station-files DIR` gives the operator's values. `--verify` compares the installed files and
units with the record of the install, and changes nothing.

Run it on the station computer as the station user. Then start `python3 scripts/guided_setup.py`: it asks
for the values of the station and installs them ([guided setup](guided-setup.md)). `--stage N` runs one stage and `--to N` runs up to
a stage. Stages 0 and 10 always run. Stage 8 has its first part only. Stage 9 installs the SDRplay or RTL-SDR
receiver when it is asked to (below).

| Stage | Steps of section 2 |
| --- | --- |
| 0 Preflight | Checks only. Refuses root, another system, a home path with a space, and core data that the script did not make. |
| 1 Quiet the computer | 3, and no desktop at start (below). |
| 2 Packages | 4, 5, 6 |
| 3 Sources | 13, for apps, network, contracts, web, modem and link. Step 14 is not needed. |
| 4 Core | 15 (core tree only), 21, 25 |
| 5 Web screen | 22, 28 |
| 6 Settings and service | 8, 27 |
| 7 Station screen | 35 |
| 8 Radio, first part | 9, 30, 31 and the controller with no radio. |
| 9 Receiver, first part | 11, 12, 23, 24, 45, 46, 48, 51, 52, the modem programs and the station health. |
| 10 Lock check | Checks only: no active keying unit, no transmit step marker. |

The call (step 29), the service's own address (step 33) and the licence check of the channels stay
with the operator. Without the own address every send is refused. With `--station-files`, stage 8
also does steps 29 to 34 from your values (section 8), and steps 37 to 41 for a transmitter on this
computer by USB. Steps 7, 10 and 36 are still manual.

### Stage 1, quiet the computer

A station runs as few processes as it can. Stage 1 masks ModemManager first. Then it sets the
default target to `multi-user.target`, stops the display manager, starts `getty@tty1` and runs
`disable --now` on the units below that are on the computer. A login at the station is then a text
login.
With an installed station screen it does not start `getty@tty1`: that login would stop the screen.

| Unit off | Why |
| --- | --- |
| `cups.service`, `cups.socket`, `cups.path`, `cups-browsed.service` | Printing. A station prints nothing. |
| `bluetooth.service` | A station uses no Bluetooth device. |
| `kerneloops.service` | Sends kernel crash reports to a public server. |
| `switcheroo-control.service` | Selects a graphics card for desktop programs. |
| `accounts-daemon.service` | User accounts for the desktop and its login screen. |
| `networkd-dispatcher.service` | Scripts for systemd-networkd. NetworkManager runs the network. |
| `anacron.timer` | Starts missed daily jobs during the day. |
| `fwupd-refresh.timer` | Fetches firmware update lists. |
| `man-db.timer` | Rebuilds the index of the manual pages. |
| `motd-news.timer` | Fetches news for the login message. |
| `plocate-updatedb.timer` | Reads the whole disk to index file names. |

| Kept | Why |
| --- | --- |
| `ssh` | Access from another computer and the tunnel for the screen. |
| `NetworkManager`, `wpa_supplicant` | The network. A station can use Wi-Fi. |
| `avahi-daemon` | Computers are found by their `.local` name. |
| `systemd-timesyncd` | The clock. |
| `polkit`, `rtkit`, `udisks2`, `upower` | System services that other programs ask. |
| `cron` | Scheduled jobs. |
| `apt-daily` timers, unattended upgrades | Security updates. |

- `--keep-desktop` masks ModemManager only. Use it on a computer that is also a desktop.
- After `--keep-desktop` or `--undo-quiet`, later runs keep the desktop and say so. The choice is in
  `~/.local/state/marscom-install/keep-desktop`. `scripts/install.sh --quiet` removes it and turns
  the desktop and the units off again.
- Run in a terminal of the desktop, the script does not stop the desktop. The desktop goes away at
  the next start.
- The script records the old default target and the units that it turned off in
  `~/.local/state/marscom-install/quiet.record`. `scripts/install.sh --undo-quiet` puts back that
  record and removes it. ModemManager stays masked.

Stage 8, first part:

- The controller's files are `station` (`tools/`, `plans/`, `scripts/` of the checkout that holds
  the script), with the `modem` and `link` files that `I:station-files.txt` names, at their pins. They
  are in `~/.local/share/marscom-install/station/`. No base repository is needed. A script copied
  alone takes `station` at the index's pin, and stops if that controller has no no-radio mode.
- Stage 8 deletes and copies that folder. So `install.sh` refuses, with no change, when it is started from
  it. Start the one in the folder that you installed from. `--verify`, `--dry-run` and `--undo-quiet` work.
- `install.sh` alone, downloaded into any folder, is enough. It takes `install_receiver.sh` and
  `install_modems.sh` from the `station` sources that stage 3 fetches. Where the pin has no such file,
  that part is not installed and the result says so. `--sdrplay-run` is then refused. On its first run,
  `--station-files` needs a whole checkout.
- It writes `radio = none`, installs `gale-rx.service`, and enables and starts it. The unit uses the
  core's default controller socket, `/run/gale-rx/control.sock`. It installs no gale-key and no
  approver, and writes no step marker.
- A computer with a radio table, or a `gale-rx.conf` that names a radio, is not changed.
- On a computer with a radio, stage 10 lets `gale-rx`, `gale-key` and its approver run only while
  nothing can key: every transmitter in the radio table is keyed by `gale-key`, its `status` reads
  not ready, no grant and no step, and no step marker is there. Else the run ends with "TRANSMIT IS
  NOT LOCKED". This reads more than the old "no keying unit is active" test: an active unit passes
  only on its own answer, and a unit that does not answer fails.
- A run that does not complete can make a confirmation step stop counting: a new core names no PTT port until stage 8
  has entered it. Such a run saves those steps, each with the hash of its confirmation file, in
  `~/.local/state/marscom-install/tx.carry`. The next run does not count such a step as new while the same file is
  there, and stage 10 says so. Units, grants and the Pi's `tx-enabled` file are not saved. A run of all stages that
  ends well removes the file.
- On a computer with no radio, stage 10 lets `gale-rx.service` run only when it is this user's, is set to `radio = none`, says so
  on its socket, and holds no serial port and no sound device open.
- Stage 10 also lets the controller's own work on recordings run: the user units
  `gale-rx-mover.service` and `gale-rx-decode.service`, each only while its command is `gale_rx.py ...
  flush-buffer` or `gale_rx.py ... decode`, and only on one of the two computers above.

To add a radio, run `radio_install.py` from `~/.local/share/marscom-install/station/tools/`. It
replaces the unit and the setting. Do not use its `--build`: stage 9 builds the decoders.

- The first run takes the pins of the index's `main`. A later run keeps them.
  `MARSCOM_INDEX_REF=main scripts/install.sh` takes newer pins.
- The `mARScom-station` checkout must be of the version that the pins name. If the files that the installer
  uses differ, the run stops with exit 2 before any change ([Update a station](operator-setup.md#update-a-station)).
- Sources, the built web files and the empty captures directory are in
  `~/.local/share/marscom-install/`. The settings file is changed only while it is still the
  installer's example.

### Stage 9 with an RTL-SDR

Run both commands as the station user from a matching release checkout. For a station
already through stage 8 of this release, add `--stage 9` to both commands.

```sh
scripts/install.sh --rtlsdr --dry-run
scripts/install.sh --rtlsdr
```

This selects a receive-only scanner for the Nooelec NESDR SMArt v5 and compatible RTL2832U
receivers. Choose one receiver. The installer refuses SDRplay options with `--rtlsdr` and
will not replace an installed SDRplay receiver. Updates remember the choice.

The distribution supplies librtlsdr. A USB rule grants the station user access to devices
with IDs `0bda:2832` and `0bda:2838`. The module blacklist applies system-wide to
`dvb_usb_rtl28xxu` and `rtl2832_sdr`. This affects TV use. If the TV driver already holds
the dongle, unplug it and restart the computer before reconnecting it.

Without a dongle the install finishes and the scanner waits. Use
`journalctl --user -u ale-scan -f` to check the wait, then plug in the receiver.
Check `~/greybeard-ale/local/ale-scan.log` for direct sampling and scan activity.
The default amateur plan becomes `hfn-rtlsdr`. A custom plan must fit the receiver.
The scanner selects the HF path automatically. No SDRplay API or acceptance flag is needed.

WWV follows the station settings. Without an executable `wwv_live`, the scanner uses
the host clock. With a decoder and a WWV plan, the scanner can run clock checks unless
`~/greybeard-ale/local/scan/wwv-off` is present at startup. The RTL-SDR option leaves
that file alone.

Preview removal with `scripts/install.sh --remove-rtlsdr --dry-run`, then run
`scripts/install.sh --remove-rtlsdr` on its own. It stops the receiver units and removes
unchanged installer files. It keeps shared packages, recordings, settings and pre-existing
rules. Edits to supplied plans made during compilation also survive removal.
The installer checks the saved inventory against its checksum before stopping
services. For older inventories without a checksum, it checks the required
receiver files. If the inventory is missing or invalid, removal stops before
disabling services. Restore `~/.local/state/marscom-install/rtl-files.json` from a
backup of the same installation before retrying. Keep the other installer state
files intact. Reconnect the dongle to apply the remaining USB rules.

Stage 9, SDRplay receiver (receive only; `scripts/install_receiver.sh`):

- Get `SDRplay_RSP_API-Linux-3.15.2.run` from the vendor, read its licence, then run
  `scripts/install.sh --sdrplay-run FILE --accept-sdrplay-licence`. The script checks the file against a
  pinned sha256, extracts it and copies the library, headers and service. It does not run the vendor's
  installer. A driver that the vendor's installer already put there is used as it is.
- `sdrplay.service` is enabled. No sudo rule is made.
- User units `ale-scan` and `ale-engine` in `~/greybeard-ale`. With no receiver, `ale-scan` waits for one.
- The input is `sdrInput` of the `ale-scan` row. With no `/etc/greybeard-ale/radios.json`, it is copied from
  the station values to `~/greybeard-ale/local/sdr-table.json`, and a value that you change there is kept.
- Recordings and words go to the records folder, or to `~/greybeard-ale/local` while it is not mounted.
  No step removes them.
- Not installed: the overflow engine, WWV time (`phoenix-wwv`), and the two kernel settings of step 18
  (they are a copy of one computer's `/etc`).

Stage 9, modem programs (`scripts/install_modems.sh`), on every station:

- Built at the pins of `mARScom-modem` and `mARScom-link`, and built again only when a pin changes.
  A build takes some minutes and runs at nice 19. The build folder is removed after it.
- In `~/.local/lib/greybeard-ale/rx-sched/bin`: `m110a_rx`, `m110d_rx`, `m110d_tx`, `m110a_tx_file`,
  `modem_tx_wav`, `m110_lan`, `appc_rx`, `appc_tx`, `ale-rx`, `ale-link`, `s5066-node`,
  `reencode_check.py` and `reencode_serial.py`. `BUILD.json` beside `bin/` names the pins.
- `m110a_tx` (600H, 1200H) is in `~/.local/lib/greybeard-ale/m110a-build/bin`, and a copy of
  `m110a_tx_file` in `~/.local/lib/greybeard-ale`, where `gale-tx` looks when you run it by hand.
- `~/greybeard-ale/bin` holds what the receiver's engine needs for the verdict of each recording:
  `m110a_rx`, `m110d_rx`, `appc_rx`, `modem_tx_wav`, `m110d_tx`, `appc_tx`, `reencode_check.py`
  (110A content check) and `reencode_serial.py` (110D and App. C content check).
- All of it works without the MELPe source. Digital voice without MELPe stays manual.

On a station with its radio side, stage 9 also adds lines to `gale-rx.conf`, each only where the key
is absent, and restarts `gale-rx` once:

- `ale-link`: the installed program.
- For a transmitter on this computer by USB also `audio-source = rtp:239.192.85.9:5008:lo` and
  `live-socket = /run/gale-rx/live.sock`, and three units: `gale-rtp-send` (the sound card's capture
  side as an RTP stream on this computer only), `gale-live-110a` (110A and App. C) and
  `gale-live-110d`. The recorder, `ale-link` and the live decoders read that one stream
  (`docs/station-controller.md`, "The recorder on a stream"). These units talk no CAT and no PTT.
  Stage 10 lets them run only while each is exactly as written by the script.
- For a transmitter on a Raspberry Pi also `live-socket`, and `gale-live-110a` and `gale-live-110d`. They
  join the Pi's stream beside `draws-rtprecv`, with the group, port and interface of
  `/etc/draws-station/rtp.env`; with no `RTP_IFACE` the system picks the interface. There is no sender on
  this computer, and the recorder keeps its source. A file with no multicast `RTP_DEST` or no `RTP_PORT`
  stops the run. After a change of that file, run the script again: until then stage 10 fails.
  The units wait for the network and `draws-rtprecv`.
- An `audio-source` or `ale-audio-source` that you set is kept. Then the sender and the live decoders
  are not installed. Units of the same programs that were installed another way are not changed.

Still manual: the 5066 node's settings (`s5066-node`, `s5066-air`) and the Appendix A transmitter
(`gale-appa-tx`), 3G ALE (`ale-rlsu-*`), the link-quality database, the decode deferral settings
(`defer-lag-s`, `scanner-lag-file`).

Stage 9, records folder:

- A disk that is mounted at `/srv/greybeard-store` is used as it is. The script does not format,
  clean, move or re-own anything on it. It makes only `greybeard-ale/HOST` where that is missing.
  It warns when the disk is mounted without `noexec`.
- A disk that is set up (an `/etc/fstab` line or a mount unit) but not mounted is not replaced by a
  folder. Nor is a `/srv/greybeard-store` that holds files. The result says `manual`.
- Otherwise the folder `/var/lib/greybeard-store` is mounted there by
  `srv-greybeard\x2dstore.mount`, `noexec,nosuid,nodev`, with `bindfs`. A plain bind mount does not
  work: gale-rx takes a store only when `os.path.ismount` says it is a mount point, and that is
  false for a bind mount of a folder of the same disk.

Stage 9, station health and time:

- `marscom-health.timer` runs `tools/station_health.py` every 5 minutes. It is the station health of
  `tools/ale_health.py`, plus a warning when the records store has less than 30 GB free. gale-rx
  pauses recording below 10 GB. Nothing deletes a recording. The core shows the file
  (`health-file`). With no WWV program (`wwv_live`) there is no WWV clock fix, so the health judges
  the host's clock: it warns only when chrony does not answer, is not synchronised, or has an error
  bound over 0.5 s. No standard governs that limit.
- The idle CPU notice: when CPU stays high while the station is idle, the station screen names the
  busy process. `greybeard-health.timer` starts `integration/tools/health_sample.py` once a minute as
  a oneshot user unit; there is no daemon. The sampler logs CPU, memory and temperatures under
  `~/.local/state/greybeard-health/` and writes `idle-cpu.json` there. The core reads that file
  (`idle-cpu-file`; a value that you set is kept).
- The limits are `~/.config/greybeard-ale/idle-cpu.json`, from `health/idle-cpu.json` of your values.
  The sampler has no default limits. With no file, or a file that is not valid, it raises no notice.
  It also raises none while the controller's socket, `gale-key`'s socket (`key_socket`) or a unit of
  `test_units` cannot be read. A unit of `test_units` that is not on this computer runs no test, and
  does not stop the notice; the run and the sampler name it. The run says which of the others applies, as
  a `manual:` line.
- A unit in `expected_units` under its old name is also expected under the name it has now:
  `appliance-core.service` as a user unit, `ale-health.service` as `marscom-health.service`, and
  `gale-live-110a`, `gale-live-110d`, `gale-appa-tx` and `gale-rtp-send` without the radio's suffix.
- To give an installed station the sampler, update the checkout, then run `scripts/install.sh
  --stage 9`. It does not run the radio setup and does not change a station record. To give new limits
  to an installed station, run `scripts/install.sh --stage 8 --station-files DIR`; a file that you
  changed on the station is kept. Stage 8 does its other work too.
- `chrony` replaces systemd-timesyncd. A local time server goes in `DIR/chrony/timesync.conf`, for
  example `server 192.0.2.10 iburst prefer`. Only `server` lines are accepted, with `iburst`, `prefer`, `minpoll` and `maxpoll`. The pools of
  chrony's own settings stay as the fallback (a stock Mint or Ubuntu names internet pools there; a
  computer that already has its own chrony settings keeps them). To undo:
  `sudo apt-get install -y systemd-timesyncd`, then `sudo systemctl enable --now systemd-timesyncd`,
  then remove `/etc/chrony/conf.d/greybeard-timesync.conf`.
- The GPS reader unit is installed. It is enabled only when an Arduino UNO R4 Minima is there by its
  USB id and answers as `firmware/gps_pps_r4` does. The script uploads no firmware.
- The record is `~/.local/state/marscom-install/installed.record`, mode 0600: the pins, the
  checksums of the installed files and the state of the units. It holds no settings file, table or
  station value. A run that does no work keeps it.

### The screen from another computer

The core serves the screen to the station computer only, and it stays so. Use an SSH tunnel from
another computer. The station needs an SSH server that accepts your key. The install script sets up
neither.

```sh
ssh -N -L 4101:127.0.0.1:4101 USER@STATION    # leave it running
```

Then open `http://127.0.0.1:4101/` on that computer.

- The local port must be 4101. The core checks `Host` and `Origin`, and the web screen names
  `ws://127.0.0.1:4101`. So one computer can show one station at a time.
- Nothing on the station changes: no proxy, no login server and no firewall rule for the screen.
  SSH gives the login and the encryption.

**A tunnel user can do all that a person at the station can do.** The core cannot tell them apart:
each `y` question and STEPS answer (dummy load, PTT, on air), training, EMCON, the settings, a
station restore, a cipher install, and core calls that read or write files as the station user.

### A monitor at the station (stage 7)

```sh
scripts/install.sh --screen monitor            # this station has a monitor
scripts/install.sh --stage 7 --screen none     # remove it
```

With no option and a terminal, the script asks `Does this station have a monitor?`. With no
terminal and no option it says `not chosen`, or it keeps the screen that is installed. After the
answer `n` it does not ask again: `--screen monitor` changes that.

The stage needs Linux Mint. Ubuntu's chromium is a snap stub, and the script refuses it. It stops
if `apt` would remove a package. It installs:

- `cage`, Mint's `chromium` and `libpam-systemd`, and the system user `gale-kiosk`.
- The files of `W:kiosk/` at the pin: the launcher, the wait page, the PAM file and the chromium
  policy.
- The units `gale-kiosk` (on tty1, in place of the login there) and `gale-kiosk-fallback`.

The check: the unit is enabled and active, its chromium holds a connection to `127.0.0.1:4101`,
and neither chromium nor cage listens on the network. The core does not change.

**The chromium policy is for the whole computer.** Every chromium on it, also the one of your own
user, then opens the station screen only.

**A login.** `Ctrl+Alt+F2` gives a login while the station screen runs. If the screen fails 5 times
in 10 minutes, the monitor goes dark between the tries, and then shows a login on tty1. To try
again: `sudo systemctl reset-failed gale-kiosk && sudo systemctl restart gale-kiosk`.

**The desktop.** The unit starts with `multi-user.target`. If the computer starts the desktop, the
desktop can take the monitor. The script says so.

`--screen none` removes the units, the files, the policy and the user, and gives tty1 its login
again. The packages stay.

Left out, against `B:scripts/install_gale_kiosk.sh`:

- The walk relay (a test drives the kiosk through it).
- `gale-kiosk-vt`, which waits for the core and watches for the end of the tries.
- The state service. The wait page works without its file: it says that the core is not answering
  and opens the screen when the core answers. It shows no reason.

GitHub Actions runs the stage on the Mint image with a screen that only exists in memory
(`WLR_BACKENDS=headless`). Only a real monitor proves the graphics driver, the seat, the keyboard,
`Ctrl+Alt+F2`, the start with the boot splash, and that the picture is right.

### What the run showed

- The step 4-6 package names are correct on the Linux Mint 22.3 and Ubuntu 24.04 images.
- The Node 18 and npm 9 of the distribution build the web screen. Node 24 is not necessary for the
  build (step 6).
- A send before any service table is installed is refused, with and without a named service.
- `sudo -n` (step 2) is not necessary for these stages.
- The controller with `radio = none` starts, the core reports it as answering, and it holds no serial
  port and no sound device. A send stays refused: the `amateur` service has no address of its own.
- The same holds on a computer that has version 1 of the script, after a run of this version.
- With no radio table, the core's `status` still reports `gale_key_fitted` true, and `station_health`
  reports that the radio table has no radio.
- A privileged container with systemd runs the full install. The workflow uses one for a clean
  Ubuntu 24.04 and a clean Mint 22.3, and uses the runner for the headless browser.

### A fresh run

`scripts/install.sh --fresh --station-files DIR [--screen monitor|none]` removes what the installation built and
builds every program again from source. It needs no terminal and asks nothing. `sudo` must run without a password.
`--dry-run` prints the plan. `MARSCOM_INDEX_REF` selects the pins (default: `main`).

Exit: 0 passed. 1 a step failed, a program was not proven, or a record was not held. 2 refused before any change to
the installation: a refusal of step 1 or a failed download of step 2.

It does these things in this order (`scripts/install_fresh.sh`, `scripts/fresh_records.py`):

1. Refuses: no or invalid station values, pins that cannot be read, a test or a transmission in progress, less than
   5 GB free, no SDRplay driver (unless using `--rtlsdr`, give `--sdrplay-run` and `--accept-sdrplay-licence`), fetched sources with local
   changes, a controller or receiver that the script did not install.
2. Downloads everything that the stages take from the network, into `~/.local/share/marscom-install/download`:
   - The missing apt packages of stages 2, 7 and 9 (`apt-get update`, then `--download-only`). The stages install
     them and do not run `apt-get update` again. A computer with no `git` or `npm` gets the stage 2 packages
     installed here.
   - The index and each source at its pin, as bare Git copies. For a transmitter on a Pi also
     `phoenix_nest_mars`. Stage 3 fetches from these copies.
   - The npm packages of the lock file of `mARScom-web`, into a new npm cache (`npm ci --ignore-scripts`). Stage 5
     builds from this cache (`prefer-offline`).

   The folder is made new at each run, and a run that passed removes it. No program that an earlier run built is in
   it. If a download fails, the run ends with exit 2 and the old installation is not changed. Then it looks again
   for a test or a transmission.
3. Notes what must be held: `/srv/greybeard-store`, the recordings of the core and the receiver, earlier
   `core-backups`, the service and channel tables and address files, the settings lines, the station's SSH key,
   gale-key's state and step markers.
4. Stops the controller first, then the live decoders, the Appendix A transmitter, the timers, the catch-up and LQA
   services, the receiver, the GPS reader, the tuner daemon, the message core and the screen. gale-key and its
   approver are not stopped.
5. Copies the core's database, verifies the copy and moves the database into `core-backups/<UTC>-fresh` beside it.
   Nothing of it is deleted. The new core starts on an empty database, and the station values are set in it.
6. Removes the fetched sources, the build folders (also the core's in `~/.cache`), the built programs, the program
   tree, the web build and the stamps. Then it runs all stages. It keeps the SDRplay driver and the packages.
7. Starts what ran before. Restarts gale-key and its approver where they ran (`try-restart`): a running gale-key
   left its port at B0, so its re-open raises no line. A keying unit that did not run is not started.
8. Runs `--verify`. Writes `~/.local/state/marscom-install/fresh-programs.record`: each program of
   `docs/install-programs.md`, the controller tree and the tuner, with the source commit, the hash and the build
   time. A program that is missing or older than the run fails the run. The MELPe library is built again and proven
   only with `--melpe-source DIR`. Without it the run keeps the library that is there and says that it did not build it.
9. Compares what was noted. A difference is a line `RECORDS BREACH: ...` and exit 1. A file may grow; it may not
   be gone, shorter or rewritten. A table may change only to the file of the station values. A service table that was published
   without `messages.module` may also get that column. The names are in
   `fresh.records.breach` in the state folder.

The run does not set a step marker and does not grant ALE ANSWER. After a run that was stopped or failed, run it
again.

### A download that fails

A download is tried again when the network fails: six times (waits of 10, 20, 30, 30 and 30 seconds), and no more
than three tries that lasted 45 s or more (a stalled line). The sources of stage 3 have the same limits with waits
of 2, 5, 10, 20 and 30 seconds. A normal install and a fresh run do this.
A hash that does not agree, a bad lock file and a pin that is not there are not network failures: they are not tried
again. After the last try the message says that the internet connection broke and that the setup can be started
again. For a fresh run that had not yet stopped or removed anything, it also says that the old installation was not
changed. Each try is in the run log.

No download waits without end, but the message can take minutes. Git ends a transfer after 60 s below 1000 bytes/s;
a connection that gets no answer ends after about 134 s, which is not a limit of ours. npm uses three connections, so
that a line of 100 kB/s is enough. apt does not retry by itself, and it ends a connection that sends nothing for 30 s.
apt downloads the packages before it installs one, so a broken download installs nothing. `apt-get update` has three
tries; when it still fails, the run goes on and the download of the packages decides: it reads the lists again at
each try.

| The line, from the middle of a download | apt, lists | npm packages | A source |
|---|---|---|---|
| Is lost: time to the message | 3 minutes | 2.5 minutes | 2 minutes |
| Sends nothing: time to the message | 8 minutes | about 13 minutes (calculated) | 6 minutes |

The other times are measured.

A normal update of an installation downloads first, as a fresh run does: the sources that it will move, the web
screen's npm packages when its pin changes, and the missing system packages. Only then is a source folder changed.
When a download fails there, the installed release stays as it was, `--verify` still passes and the same command can be
started again. A run that moves no source downloads nothing more. A first install and a script that was copied alone
do not download first.

### Sources from another place

`MARSCOM_GIT_BASE=URL scripts/install.sh` takes each repository from `URL/REPO.git`. Without it the sources are on
GitHub.

A fresh setup that our controller computer (Saga) starts sends the sources to the station by ssh, into
`~/.local/share/marscom-git/`. The station needs no login to Saga. The version list is that of Saga's bare
repositories. A pinned commit that they do not hold is a `REFUSED` line.

To uninstall these copies, delete `~/.local/share/marscom-git/`. It holds only copies of public repositories.
`--fresh` and `--verify` do not read or remove it.

## 8. Your station values

`--station-files DIR` takes your own values from one directory. Keep it private: never put it in a
public repository. The script checks every file before it changes anything, refuses a file that it
does not know, and prints no value. Every file is optional. A value that you change later is kept,
and the run says so. Paths that point to an old installation are not used.

To check a directory without an install, on a computer with `python3` only:
`python3 -I scripts/station_values.py check DIR`. It reads the files with the programs that use them at
run time. It refuses:

- A service in `book.csv`, `core-channels.csv`, `identity/`, `peer/` or `channels/` that has no table in
  `services/` or `plans/services/`. A service name is the one `tools/services.py` accepts.
- An own address that no call in the file matches to the service's `call_pattern`. An ALE address has
  letters and digits only (MIL-STD-188-141B Appendix A, A.5.2.4.4). The station call can have `-`.
- A channel table or radio table that its loader refuses (`tools/channels.py`,
  `load_radio_table` in `tools/gale_rx.py`), or a transmitting model that `radio_install.py` does not offer.
- A name in `gale-key.conf` that `gale-key` does not have, or a `ptt-line` there that disagrees with
  `core-settings.conf`.
- A tuner `port` under `/dev/serial/by-id/` with no `usb-serial`.

It notes, and does not refuse: extra files under `ram/`, `radios/`, `health/` and `chrony/`, the columns
`ant_rx` and `ant_tx` of `core-channels.csv` (the station channel table alone sets the tuner ports), and a
`radios.json` that is `{}` (no radio table) or holds only the receiver's row under `radios` (stage 9 takes
`sdrInput` from it).

| File | What it sets | Example line (invented) |
| --- | --- | --- |
| `appliance.conf` | The station call (`station` only; the other settings are not used) | `station = TEST-A` |
| `book.csv` | Address book; columns `name,service` and optionally `kind,call,ri,ale,members,note` | `TEST-B,amateur` |
| `core-channels.csv` | The core's channel plan; columns `name,service` and optionally `label` | `14BALE,amateur` |
| `core-settings.conf` | The PTT line | `ptt-line = RTS` |
| `services/<service>.json` | A service table (`docs/services.md`) | copy `plans/services/amateur.json` |
| `channels/<service>.json` | A channel table. A row's optional `ale_2g` and `ale_3g` (`true` or `false`, default `true`) allow 2G and 3G ALE link establishment on it | copy `plans/channels/amateur.json` |
| `identity/<service>/own_address.txt` | The service's own calls, ALE addresses (no `-`) | `TESTA` |
| `identity/<service>/own_5066_address.txt` | Your STANAG 5066 node address (Annex A: 28 bits) | `0x0000101` |
| `peer/<service>/peer_5066_addresses.txt` | Peers: ALE address and node address. Or let the script build it (below) | `TESTB 0x0000102` |
| `chrony/timesync.conf` | Your local time server, `server` lines only (stage 9) | `server 192.0.2.10 iburst prefer` |
| `radios.json`, `radios/` | The radio table and radio data files of a transmitter on this computer. `sdrInput` (`H`, `A`, `B` or `C`; optional) on the receive-only `ale-scan` row selects the receiver's input | `"sdrInput": "A"` |
| `gale-key.conf` | The PTT line, the sound card and the port names (`ptt-line`, `audio-card`, `cat-port`, `ptt-port`) | `ptt-line = rts` |
| `ram/run-greybeard-tx.mount` | The RAM outbox; `uid` and `gid` become the station user's | |
| `health/idle-cpu.json` | The limits of the idle CPU notice (stage 9), copied to `~/.config/greybeard-ale/` | `"hold_s": 180` |
| `ldg-tuner.conf` | The tuner's adapter (`port`, `usb-vendor`, `usb-product`, `usb-serial`, `poll-s`) | `usb-vendor = aaaa` |
| other `chrony/` files | Not used by this version | |
| `network/lan.conf`, `plans/*.plan`, `draws/upstream.env`, `draws/pi_known_hosts`, `pi/chrony-allow.conf` | Never installed: reported as manual | |
| `core.argv`, `test/*.env` | Never used: reported | |

The script also does two things that you do not type:

- **Channel plan.** It adds the calling, data and voice rows of each worked service after your rows of
  `core-channels.csv`, from the service channel tables. A row of yours with the same name stays.
- **5066 peer map.** `--peer-station-files DIR` gives the station values of another station. Give it once for
  each station. The script reads that station's `identity/` files and writes one peer line for each of its
  addresses, in each service that runs ARQ on your station. It refuses before the first change if such a
  service would get no peer, or if a directory holds a `peer/` file. Without the option your own `peer/`
  file is used. A service that runs ARQ and has no peer map is named in a `manual:` line at the end.

A setup from Saga (`tools/fresh_station.py`) uses the same two builders (`scripts/station_values.py`).

An existing station folder can hold the files of the last two rows. `core.argv` must parse as a
command line, an `.env` file must hold `KEY=VALUE` lines and `pi_known_hosts` must hold host keys.
The other files of these rows must be text only. The station call is not read from `core.argv`.

### The radio side and the tuner

Stage 8 sets them when `radios.json` has one transmitting row with `driver` `gale-rx` and `ptt`
`gale-key`. A transmitter on a Raspberry Pi (`draws-unit`) is in the next part.

- `S:tools/radio_install.py` installs `gale-rx`, `gale-key` and its approver. The radio table is
  file is installed as it is, the receive-only SDR row too. A PTT port that its transmitting row does
  not name goes into `gale-key.conf` as a `/dev/serial/by-id/` link.
- **The station is in EMCON (radio silence) after an installation and after each restart.** It sends nothing, and it
  never goes back to automatic transmission by itself. To release it, press F11 on the station screen. The question
  tells how many messages wait and which automatic modes are on. Press `y` to release, or `n` to stay in EMCON. The
  installer never releases it.
- **The station does not transmit after a new install.** `gale-key` and its approver are not enabled and
  not started, and the port rule does not start `gale-key` at a plug-in. The first open of the PTT
  port raises both lines for a moment. Connect the radio to a dummy load and restart the computer. Then start
  `python3 scripts/guided_setup.py` and select "Make the station ready to transmit" (`docs/guided-setup.md`). It
  starts and enables the programs that transmit, with radio silence (EMCON) on. From then, they start at each start
  of the computer, and at each start the radio can transmit for a moment, also when no person is there. A dummy load
  or a radio that is off is safe. The DUMMY LOAD step of `--fresh` enables them also. Then follow `docs/gale-tx.md`.
- Until `gale-key` is started, the controller defers every tune (the keyed guard), so the radio stays on
  the frequency set by hand.
- While the message core runs, `gale-rx.conf` gets `core-unit = appliance-core.service`, under the lock
  on the file's directory, and the controller is restarted. Another `core-unit`, or a `core-cgroup`, is
  left as it is. Without the line the controller refuses every SIS client.
- The controller opens the CAT port. The kernel raises RTS and DTR on it for a moment
  (`S:tools/radio_drivers.py`, `open_serial`). On the SCU-17 the radio keys from the other port. A
  radio that takes transmit from a line of its CAT port must have that menu off.
- A radio that is switched off: the install finishes and says so. Switch the radio on later.
- USB ports or sound card not there: nothing of the radio side is installed and the controller stays
  with no radio. Connect the cable and run again.
- The radio's settings are installed once. A later run does not change settings, the radio table,
  records or gale-key's state. When the checkout has a new version, a later run updates the program
  files (the tree, the controller's copy and gale-key's copy) and restarts `gale-rx` once. It never
  restarts `gale-key`: it says so when gale-key's code changed.
- With `ldg-tuner.conf`: the daemon (`S:docs/ldg-tuner.md`), its port rule and the user unit
  `ldg-tuner`. A tuner that is off or unplugged does not stop the install. **With the daemon
  installed, a tuner that does not answer makes the controller refuse every transmit**
  (`tuner_pre_tx`). The unit removes the daemon's socket at each stop. A daemon that you switched off
  (`systemctl --user disable --now ldg-tuner`) stays off at a later run.
Check your channels against your licence. A new service or channel table on a computer with a radio
is read at the controller's next start.

### A transmitter on a Raspberry Pi

When the one transmitting row has `driver` `draws-unit` and `ptt` `draws-send`, stage 8 installs this
computer's side. **It never changes the Pi.** The values need `draws/upstream.env` (with
`DRAWS_PI_HOST`, `PI_TX_SPOOL` and `PI_TXWAV`) and `draws/pi_known_hosts`; without them the run is
refused before any change.

- The helpers come from `C:stations/draws-pi` at the index's pin: `draws-send`, `draws-pull` and
  `draws-chanload` in `~/.local/bin`, `/usr/local/bin/draws-rtp` and `draws-rtprecv.service`.
- `~/.config/draws-station/upstream.env` is your file with one more line: the ssh options that pin the
  Pi's host key to `pi_known_hosts`, refuse an unknown key and name this station's key.
- This station's key is `~/.ssh/id_ed25519`, made when there is none. The script prints the public line
  to add on the Pi, until the Pi takes the key.
- `/etc/draws-station/rtp.env` with the wired port, the `snd-aloop` module files, the network buffer
  setting, the RAM outbox mount, the radio table, `gale-rx.conf` and `gale-rx.service`. No `gale-key`.
- `draws/upstream.env` can set `DRAWS_PI_SSH_OPTS`, more `ssh` options for the Pi (for example
  `DRAWS_PI_SSH_OPTS="-p 2222"`). The installer's options come first, and `ssh` takes the first value of
  an option, so these cannot replace the pinned host key.
- A Pi that is off or not reachable does not stop the install. After refused logins, a Pi with OpenSSH
  9.8 or later drops this computer for some minutes. The script says that the Pi answers and refuses the
  connection.
- Stage 9 then builds the modem programs, names `ale-link` and `live-socket` in `gale-rx.conf`, and
  installs the live decoders `gale-live-110a` and `gale-live-110d`. It installs no sender: the Pi sends
  the stream.
- The channel list on the Pi is manual: `tools/channels.py draws-list` into `draws-chanload`.
- Stage 10 reads only. It fails when `gale-key` runs, `draws-send` runs, the controller holds a grant,
  or the Pi has a `tx-enabled` file or cannot say. When the Pi does not answer, it says that the Pi's
  lock was not checked.
- This side is installed once. A later run does not change it.

On the Pi, set up by `C:stations/draws-pi/CHECKLIST.md`: see its steps 2 to 19, 23 and 25.

## Not verified

- The SDRplay driver itself, a real receiver, and the build of ale-scan against the vendor's header. CI
  uses a stand-in driver. Every step of section 2 that the script does not do.
- A real records disk, a real GPS board and a restart of the computer. The tests use a tmpfs disk
  and a simulated board.
- The radio side on real hardware: udev, the sound card, the CAT and PTT lines, `gale-rx` with a
  radio, and the move from the no-radio controller to it. The test uses a fake root and fake ports.
- The tuner daemon with a real tuner.
- Stage 10 on a real station with a radio: the test uses a stand-in for gale-key.
- The modem programs with a radio: CI proves them in software loopback only. The RTP sender on a
  real sound card, `ale-link` under the controller on the air, and the CPU load of the live decoders
  beside the scanner are not tested.
- Stage 7 on a real monitor: the graphics driver, the seat, the keyboard, `Ctrl+Alt+F2` and a restart.
- Stage 1 on a computer with a real desktop. The CI computers use a stand-in unit for the display
  manager.
- A real Mint 22.3 desktop. The Mint test is a container image: no display manager, no audio
  session, no udev.
- A restart of the computer with linger on.
- A sudo password prompt. The test account needs no password.
- Whether the two base repositories hold every file that the private maps name.
- The DRAWS Pi steps were read from the checklist only.
- The computer side of a transmitter on a Pi: tested against a stand-in sshd only. No real Pi, no RTP
  stream, no loopback sound card, no order to transmit.
