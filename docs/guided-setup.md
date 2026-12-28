# The guided setup of the station files

`scripts/guided_setup.py` asks for the values of your station in plain words and writes the station files. It then
offers to install them. You use only the keyboard. You do not edit a file.

Run it as the station user, in the folder that you installed from:

```
python3 scripts/guided_setup.py [--dir DIR]
```

`DIR` is the station files folder. The default is `~/.config/marscom-station-files`. Keep it private. The setup
refuses a folder in this checkout, because the checkout is public.

**Radio:** the check of a radio needs the installed programs. On a new computer, select "No transmitter" and install.
Then start the setup again and select your radio.

## What it asks

| Subject | What you need |
| --- | --- |
| Station call | The name of your station |
| Service | A service of the list, or the service file of another service |
| Encryption, for each service | On or off, and `Y` to confirm |
| Your address and STANAG 5066 node address, for each service | The person who manages the network gives the node address |
| STANAG 5066 node addresses of the other stations, for each service that uses ARQ | The person who manages the network gives them |
| Channels, for each service | A channel file, or the list of the program |
| Radio | The model, the control port, the PTT port, the sound card and the PTT line. Or "No transmitter" |
| Address book | The name, address and service of each other station |

- Enter keeps the present value. `stop` stops the setup. Each saved value stays.
- A second run shows the values. Type the number of a value to change it.
- If the setup finds more than one device, you select. The PTT line has no default.

## Encryption

The setup writes `messages.encryption` and `messages.module` in `services/<service>.json`. SETTINGS does not show
them. The operator is responsible for the choice. The ARS key is published. It is not secret.

A service file can name a module that the program does not have. The setup says so and does not install it: this
version cannot copy a module.

## Make the station ready to transmit

After a restart of the computer, a station with a USB radio cannot transmit: the programs that transmit are off. The
choice "Make the station ready to transmit" in the list of values starts them. Install your radio and restart the
computer before you use it the first time.

1. The setup asks if the radio is on a dummy load. It continues only with "The radio is on, and connected to a dummy
   load".
2. It shows the programs that it will start. Type `Y` to start them. The computer can ask for your password.
3. It examines them. If one does not run correctly, it stops each program that it started and tells you what to do.
4. It shows if the station can transmit now, or which steps are missing. Do the missing steps on the STEPS screen.

| Order | Unit | Function |
| --- | --- | --- |
| Must run before | `gale-rx.service` | The station controller. The setup does not start it. `gale-key` looks for it only at its own start |
| 1 | `gale-key.service` | Controls the PTT line |
| 2 | `gale-key-approver.service` | Records the transmit steps. It must run after `gale-key` |
| 3 | `gale-appa-tx.service`, if installed | Makes the audio of STANAG 5066 data. It keys nothing |

- The command is one `sudo systemctl start` with these units. Nothing is enabled: after the next restart of the
  computer the station again cannot transmit. If a unit was enabled before, the setup tells you and does not change it.
- The setup writes no transmit marker and does no transmit step. If the steps were done before, the station can transmit
  immediately after the start, also a message that waits.
- A program that ran before is not started again and not stopped.
- A station with its transmitter on a Raspberry Pi does not use this choice.

## Safety

- The setup looks for devices by name only. It opens no port during the search.
- A radio can transmit for a moment when a program opens its port. Before each such step the setup asks if the radio is
  on a dummy load or off. With another answer it opens no port and does not run the installation.
- The setup enables no service and writes no transmit marker. It starts services only in the choice "Make the station
  ready to transmit". The transmit steps are in `gale-tx.md`.

## How it works

- Checks: `scripts/station_values.py` (`check`, `built`) and `tools/radio_install.py --dry-run --json`. The setup has
  no other rules for a value. When this checkout does not have all the files of the radio installer, the setup uses the
  copy that `install.sh` made in `~/.local/share/marscom-install/station`.
- Each save makes a new folder beside `DIR`, checks it, and exchanges the two in one step (`renameat2`). If the power
  fails, the earlier files stay complete. The folders have mode 0700 and the files 0600.
- `radios.json` with `{}` means "No transmitter".
- The node addresses of the other stations are in `peer/<service>/peer_5066_addresses.txt`, one `ADDRESS 0xNODE` on each
  line. The program has no address of another station. With this file, do not give `--peer-station-files` to
  `install.sh`: it refuses the two together.
- Exit codes: 0 complete, 1 a step failed, 2 refused, 3 stopped by the person.

## Not included

- The copy of a module from outside the program.
- The transmit steps, and the start of the station controller.
- A test with a real radio, a real sound card, real services or a real installation.
