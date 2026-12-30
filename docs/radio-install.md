# Installing the radio side of a station

`tools/radio_install.py` sets up gale-rx (the station controller) and gale-key (the keying service) for one
transceiver, and for one SDRplay receiver when one is fitted. It is the install proposed in
`docs/proposals/93-member-radio-install.md` (greybeard-ale-public#93). The radio is a data file in `plans/radios/`
and one row in the radio table: adding a radio stays a file and a row.

It does not replace `scripts/install_gale_key.sh` or `scripts/install_rx_sched.sh`. Those stay as they are.

## Use

```
tools/radio_install.py --list
tools/radio_install.py --radio ft897d --ptt-line rts --dry-run --no-radio-check --cat-port /dev/serial/by-id/LINK
tools/radio_install.py --radio ft897d --ptt-line rts [--json]
```

Run it as the station user, not as root. It uses `sudo -n` for the root steps only (the files under `/etc`,
`/usr/local`, `/var/lib` and the systemd units). It asks nothing. An agent, a setup program or a person can call it.

| Flag | Meaning |
| --- | --- |
| `--radio MODEL` | The data file's name from `--list`. Required: see below |
| `--list` | Print the models offered, and whether each is set up to transmit |
| `--dry-run` | Print every change and make none. It still reads the radio (opens the CAT port) unless `--no-radio-check` is given |
| `--json` | One JSON object on stdout: the result, the changes, the warnings |
| `--ptt-line rts\|dtr` | The PTT line. Required for a transmitting radio. No default |
| `--cat-port`, `--ptt-port` | `/dev/serial/by-id/` links. Found when there is one device, or an interface 00 with an interface 01 beside it |
| `--audio-card NAME` | The ALSA card id. Found when exactly one USB sound card has capture and playback |
| `--audio-group G` | The group that may open the card (default `audio`) |
| `--user`, `--terminal`, `--core-port`, `--sdr-input` | The station user, the store folder name, the core's port, the SDRplay input |
| `--no-radio-check` | Do not ask the radio. The CAT port must then be given. An install of a transmitting radio is refused when the CAT port and the PTT port are on two USB devices: only the read shows which adapter is which |
| `--build` | Also run `scripts/install_rx_sched.sh --system-unit GROUP` to build the decoders |
| `--table FILE` | Install this radio table in place of the generated one (`radios/` beside it gives the data files) |
| `--outbox DIR` | The outbox `gale-key` keys from; `keyed-dir` is `DIR/keyed` |
| `--no-keying-start` | Install `gale-key` and its approver, enable neither, and give the port rule no start of `gale-key` |

Exit codes: `0` ready for the steps; `1` a change failed part way; `2` refused before any change (a bad
argument, an unknown model, a missing package); `3` not found or not answering (no radio, a radio that does not
answer at its data file's settings, no sound card, ports it cannot choose between). On `2` and `3` nothing was
changed. With `--json` an error is `{"ok": false, "exit": N, "error": "..."}`.

## What it does

1. Reads the system: the serial ports, the sound card and the SDRplay (its USB device and its API).
2. Asks a radio that supports readback for its frequency and mode on the CAT port, at the data file's settings.
   The number of queries depends on the protocol and data mode. It keys nothing. It refuses any CAT port that is not USB interface 00 (or a device with no interface
   number): the kernel raises RTS and DTR for a moment when a serial port opens, and on the PTT interface that
   could key the radio. The same applies to a dry run.
3. Writes the radio table `/etc/greybeard-ale/radios.json` with one row for the radio, the data file beside it
   in `/etc/greybeard-ale/radios/`, and a receiver row when an SDRplay and its API are both there. It checks the
   table with the controller's own loader before it writes anything.
4. Installs gale-rx's files under the user's `~/.local/lib/greybeard-ale/rx-sched`, and for a radio that
   transmits, gale-key's files, its state directory, its host file, a udev rule for the radio's two ports, and the
   gale-key, approver and gale-rx units. A file it replaces goes first to `/var/backups/greybeard-radio-install/`.
5. Enables the units. It starts none.

It never keys a radio and writes none of the step markers (`DUMMY_LOAD_CONFIRMED`, `PTT_CONFIRMED`,
`ON_AIR_ENABLED`). It ends at "ready for the steps" in `docs/gale-tx.md`: the services start at the next plug-in
of the radio's USB cable or the next boot, with the radio on a dummy load. Rerunning it with the same flags
changes nothing.

## PC-ALE-PAL models

Run `python3 -I tools/radio_install.py --list --json` to see the model names, families, hardware test
status and transmit eligibility. Use the identifier in the first column below with `--radio`. A station
table uses the same identifier followed by `.json` as its `driver_file`. The installer creates the row.
Guided setup selects transmitters. Use the radio installer for a receive-only CAT row.

| Model identifiers | CAT operation for station mode DIG |
| --- | --- |
| `ic735` | CI-V USB with four frequency bytes. Check the IC-731 compatibility setting and baud rate. |
| `ic706`, `ic706mkii`, `ic706mkiig`, `ic718`, `ic746`, `ic756`, `ic756pro`, `ic7000`, `ic7200` | CI-V USB with five frequency bytes. The IC-7200's separate 1A 04 data command is outside the station allow-list. |
| `ic7100`, `ic7300`, `ic7600`, `ic7610`, `ic7700`, `ic7800`, `ic7850`, `ic7851` | CI-V USB with data mode and filter one. Both must read back. The IC-7850 and IC-7851 share address 8E. |
| `ft817`, `ft857`, `ft897` | Five-byte CAT. Select USER-U at the panel. The D variants have their own `ft857d` and `ft897d` files. |
| `ft991` | Yaesu ASCII CAT with DATA-U, as on the FT-991A. |
| `ts480`, `k2`, `k3`, `k3s`, `kx2`, `kx3` | Kenwood-compatible VFO A and USB. The K2 uses 4800 baud and two stop bits. Other Elecraft files use 38400 baud and one stop bit. |
| `ts590` | TS-590S USB with DA1 data mode. Use `ts590sg` for the SG. |
| `ts890`, `ts990` | TS-890S USB-D and TS-990S USB-D1 via OM0. Select VFO A or the main operating band before use. |

**All new files are untested on hardware.** Compare the file's settings with the radio manual and panel,
including the serial rate, flow control, CI-V address, active VFO and audio input. For profiles using plain
USB, CAT verifies the sideband only. Check audio routing separately. Confirm tuning and readback on receive
before any transmit setup. The FT-857 and FT-897 inherit the five-byte family's transmit eligibility.
All other new profiles install receive-only under the current family rule.

The model list and framing come from [PC-ALE-PAL](https://github.com/Alex-Pennington/PC-ALE-PAL/tree/67ff773ea9a70ccbf908f6c5d2399dc32c446ae4/include/pal/radios)
and the [PC-ALE headers](https://github.com/Alex-Pennington/PC-ALE/tree/8061faf3d3f1476b502ca7cbab21c8480db348d8/include/PAL/radios).
The station tunes HF only. The VHF/UHF/SHF IC-9700 has no compatible band and is omitted.
The station uses its own [driver interface](station-controller.md#radio-drivers-physical) and readback.
PAL's CAT PTT, power, split and antenna commands are excluded. No PAL library or radio service is required.

## Things to know

- **The model comes from `--radio`.** No radio family has an identity command that the drivers allow today (a
  5-byte Yaesu has none at all). The installer has a place for one: when a family gets one, the radio's answer
  must match the data file's model, or the install stops with exit 3.
- **Transmit follows the family.** A radio gets a transmitting row only when some data file of its family has
  been tested for transmit and the family can read back. So an untested file in a walked family gets a
  transmitting row too (Recommendation 5 is by family). Other radios get a receive-only row, and gale-key is not
  installed. `--list` shows which.
- **It refuses what it will not change silently.** A directory that exists with another mode or owner, a
  `/usr/local/bin/gale-key` that is not a link, a member of the `gale-ptt` group, and a rerun that would turn a
  transmitting radio into a receive-only one (it would leave gale-key enabled) all stop the install with exit 2.
  A home path with spaces is refused.
- **One transceiver and one SDR.** A second radio is not supported yet.
- **The SDRplay API is a hand install.** The installer reports it missing and downloads nothing. Without the
  SDRplay and its API the table has no receiver row; rerun the installer when they are there.
- **Decoders.** The installer does not compile the decoders unless `--build` is given. It warns when they are absent.
- **Not tested on a radio.** The tests use a fake root and a fake serial port. The sudo steps, systemd, udev and
  the serial open on a real radio are untested.
