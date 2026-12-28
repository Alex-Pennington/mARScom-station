# The guided setup of the station files

`scripts/guided_setup.py` asks for the values of your station in plain words and writes the station files. It then
offers to install them. You use only the keyboard. You do not edit a file.

Run it as the station user, in the folder that you installed from:

```
python3 scripts/guided_setup.py [--dir DIR]
```

`DIR` is the station files folder. The default is `~/.config/marscom-station-files`. Keep it private. The setup
refuses a folder in this checkout or in any git checkout, because a checkout can be public.

**Radio:** the check of a radio needs the installed programs. On a new computer, select "No transmitter" and install.
Then start the setup again and select your radio.

## What it asks

| Subject | What you need |
| --- | --- |
| Station call | The name of your station |
| Service | A service of the list, or the service file of another service |
| Encryption, for each service | On or off, and `Y` to confirm |
| Your address, for each service | The form that the service uses. The setup shows it |
| Your STANAG 5066 node address, for each service that uses ARQ | The person who manages the network gives it |
| STANAG 5066 node addresses of the other stations, for each service that uses ARQ | The person who manages the network gives them |
| Channels, for each service | A channel file, or the list of the program |
| Radio | The model, the control port, the PTT port, the sound card and the PTT line. Or "No transmitter" |
| Address book | The name, address and service of each other station |

- Enter keeps the present value. `stop` stops the setup. Each saved value stays. After one Ctrl+C the setup asks the same
  question again. A second Ctrl+C stops it.
- A station in use keeps its call. The setup reads the call and does not ask for it. It never changes it. If your files
  name another call, let the setup write the call of the station in your files.
- Only for a wrong call: SETTINGS, Station call, on the station screen sets a new one. This is not a normal step.
  The station then makes new keys. After the next restart it uses the new call with a new, empty message store. The old
  store is kept, but the station does not show its messages. Then start the setup again and install: the new store needs
  your address book and channels.
- The installer adds only the channels that have an `ale_role` to the channel plan of the message core. A normal message
  names no channel, so it does not need the plan: the station controller selects the channel. If a message names a channel
  that is not in the plan, the core refuses it: `refused: no channel NAME in the channel plan`.
- A second run shows the values. Type the number of a value to change it.
- If the setup finds more than one device, you select. The PTT line has no default.

## Encryption

The setup writes `messages.encryption` and `messages.module` in `services/<service>.json`. SETTINGS does not show
them. The words for each set of message rules are in `plans/message-rules.json`. The operator is responsible for the
choice. The ARS key is published. It is not secret.

A service file can name a module that the program does not have. The setup says so and does not install it: this
version cannot copy a module.

## Make the station ready to transmit

After a restart of the computer, a station with a USB radio cannot transmit: the programs that transmit are off. The
choice "Make the station ready to transmit" in the list of values starts them. Install your radio and restart the
computer before you use it the first time.

1. The setup asks if the radio is on a dummy load. It continues only with "The radio is on, and connected to a dummy
   load".
2. It shows the programs that it will start. Type `Y` to start them. The computer can ask for your password.
3. It makes sure that radio silence (EMCON) is on, and turns it on if it is off. If it cannot do this, it starts nothing.
4. It starts the programs and examines them. If one does not run correctly, or if radio silence does not stay on, it
   stops each program that it started and tells you what to do.
5. It shows how many messages wait and which transmit steps are missing.
6. Examine the messages that wait on the OUTBOX screen. Cancel each message that you do not want to send.
7. Press F11 on the station screen. The question tells how many messages wait and which automatic modes are on. Press
   `y` to turn radio silence off, or `n` to keep it on. Only this `y` lets the station transmit again.
8. Do the missing transmit steps on the STEPS screen.

Each start of the message core turns radio silence on, also when it was off before. It stays on when the start of the
programs fails. The setup never turns it off. The automatic permissions go off with it: give them again when you need
them. Messages and settings do not change. While the practice (TRAINING) is on, the setup starts nothing, because it
cannot then turn on the radio silence of the real station.

| Order | Unit | Function |
| --- | --- | --- |
| Must run before | `gale-rx.service` | The station controller. The setup does not start it. `gale-key` looks for it only at its own start |
| 1 | `gale-key.service` | Controls the PTT line |
| 2 | `gale-key-approver.service` | Records the transmit steps. It must run after `gale-key` |
| 3 | `gale-appa-tx.service`, if installed | Makes the audio of STANAG 5066 data. It keys nothing |

- The command is one `sudo systemctl start` with these units. Nothing is enabled: after the next restart of the
  computer the station again cannot transmit. If a unit was enabled before, the setup does not change it.
- The setup writes no transmit marker and does no transmit step. The steps that were done before stay valid. Radio
  silence holds the station, not the missing steps.
- A second Ctrl+C or a closed terminal does not stop the rollback. If a program stays on, the setup tells you to switch
  the radio off.
- If a port rule of the computer starts `gale-key` when the USB cable is connected, or if a unit is enabled, the setup
  names it. After a restart the station then transmits only when you turn radio silence off with F11 and `y`.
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
- `install.sh` installs a radio one time only. After the installation, the setup compares the installed radio values
  with your files. If they are different, or if the radio is not installed, it says so and ends with exit code 1.
- If the station keeps another call or another value than your files give, the setup names it and ends with exit code 1.
  `install.sh --verify` names it also, and ends with exit code 1 for another call.
- While the station controller uses the control port, the setup cannot ask the radio. It says so and opens no port.
- Exit codes: 0 complete, 1 a step failed, 2 refused, 3 stopped by the person.

## Not included

- The copy of a module from outside the program.
- The transmit steps, and the start of the station controller.
- The change or the removal of an installed radio.
- A test with a real radio, a real sound card, real services or a real installation.
