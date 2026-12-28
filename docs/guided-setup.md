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

## Safety

- The setup looks for devices by name only. It opens no port during the search.
- A radio can transmit for a moment when a program opens its port. Before each such step the setup asks if the radio is
  on a dummy load or off. With another answer it opens no port and does not run the installation.
- The setup starts no service, enables none and writes no transmit marker. The transmit steps are in `gale-tx.md`.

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
- The start of the keying services after a restart.
- A test with a real radio, a real sound card or a real installation.
