# The guided setup of the station files

For initial installation, run `scripts/install.sh --guided`. To change installed values,
open [mARScom Station Setup](operator-setup.md) again. It uses the editor described below.
The editor has the transmit choices only when a USB radio that transmits is installed.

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
- An ALE call in a service that you added needs the service in your station, `ale` among the waveforms of its service
  file, and your address in it. The call goes on a channel that you pick on the BOOK screen, or on the channel that the
  station names for the service. Only a channel with an `ale_role` can be picked. With no pick, the service file needs a
  `park_channel` (under `receive`) that is one of its channels, or the radio must be on a channel of the service. If
  neither holds, the station refuses: `names no send channel`. Restart the computer after you add a service.
- A second run shows the values. Type the number of a value to change it.
- If the setup finds more than one device, you select. The PTT line has no default.

## The radio: control port and PTT port

The radio interface can be one USB device with two ports, or two separate USB adapters.

- **One device with two ports.** The setup takes the second port as the PTT port by itself. It never takes the first
  port of one device as the PTT port: a swap of the two can make the radio transmit.
- **Two adapters.** Select the control port, then the PTT port. For each port the setup shows the adapter: its type,
  its serial number and its USB socket. To find which adapter is which, remove one and look again. The setup asks if
  the radio is on a dummy load before it opens a port. If the two are in the wrong order, the radio does not answer.
- **With two adapters the setup must read the radio one time**, to know which adapter is which. The radio must be on,
  and connected to a dummy load. There is no "Save the values without this check". If you cannot do this, nothing is
  saved. You can select "No transmitter" and add the radio later. The one exception: the station uses exactly these
  two ports already.
- On a new computer your account cannot open the control port yet. The setup then says so, and the computer can ask
  for your password. You do not have to sign out.
- The installation reads the radio too. It refuses a radio with two adapters that does not answer. This applies also
  to station files that you wrote yourself.
- An adapter needs no serial number of its own. Two adapters of the same type with no serial number of their own, or
  with the same number, are refused: the computer cannot tell them apart. Use two adapters of different types, or an
  interface with two ports.
- **One port for both control and PTT is not supported.** The keying program holds the PTT port for itself, and the
  station controller holds the control port for itself. Use an interface with two ports, or add a second adapter for
  the PTT line.

The list of radios marks each model that nobody has tested on a real radio. Do the first transmission of such a radio
into a dummy load. The models that cannot transmit are in columns under their own heading.

"Go back" at a port, at the sound card or at a failed check returns to the radio question. The setup does not ask
"IS THE RADIO SAFE" before the installation when the files name no transmitter and this computer has none installed.

## The sound card of an installed radio

Station Setup has the row "Radio sound card" when this installation installed a radio on this computer. It lists the
sound cards by name. It opens no port and no sound device, and it keys nothing.

1. Select the card. A card that is absent, or that is not a USB card with an input and an output, is
   refused with the remedy.
2. The setup shows the old and the new card. Type `Y` to save it, then finish and install.
3. The installation shows the change again. After its `Y` it asks for your password, if it needs it, before it changes
   anything. Then it writes the radio table, the controller's unit and the keying settings, and reads them back. The
   change of the card restarts no program, but other parts of the same installation can restart the station programs.

**Do not transmit on the air before these steps are done.** The levels of the new card are not those of the old one.
The station does not block a transmission for this reason.

1. Connect the radio to a dummy load. Restart the computer.
2. Set the receive level and the transmit drive on the RADIO screen.
3. Confirm DUMMY LOAD again on the STEPS screen: the radio table changed, so the earlier confirmation does not count.
4. In Station Setup select "Test the transmitter into the dummy load". It must pass.

If the change stops before its end, the setup, `--check` and `install.sh --verify` say that it is not complete. The
station can then be on two sound cards. Do not transmit, also not into a dummy load. Finish and install again: this
completes the change. You can also select the earlier card first.

The installation refuses the change, and writes nothing, when a person changed one of the three files by hand.

## Encryption

The setup writes `messages.encryption` and `messages.module` in `services/<service>.json`. SETTINGS does not show
them. The words for each set of message rules are in `plans/message-rules.json`. The setup names the rules of ARS "the ARS rules". The operator is responsible for the
choice. The ARS key is published. It is not secret.

A service file can name a module that the program does not have. The setup says so and does not install it: this
version cannot copy a module.

## Make the station ready to transmit

A new installation does not transmit: the programs that transmit are not enabled. The choice "Make the station ready
to transmit" in the list of values starts them and enables them. They then start at each start of the computer. Install
your radio and restart the computer before you use this choice the first time.

**At each start of the computer the radio can transmit for a moment, also when no person is there.** A radio on a
dummy load, or a radio that is off, is safe.

1. The setup asks if the radio is on a dummy load. It continues only with "The radio is on, and connected to a dummy
   load".
2. It shows the programs that it will start and the programs that will start with the computer. Type `Y` to do this.
   The computer can ask for your password.
3. Before it starts a program, it makes sure that radio silence (EMCON) is on. If it cannot do this, it starts nothing.
4. It starts the programs and examines them. Then it enables them. If a step fails, or if radio silence does not stay
   on, it stops each program that it started, disables each program that it enabled, and tells you what to do.
5. It shows how many messages wait and which transmit steps are missing.
6. Examine the messages that wait on the OUTBOX screen. Cancel each message that you do not want to send.
7. Press F11 on the station screen. The question tells how many messages wait and which automatic modes are on. Press
   `y` to turn radio silence off, or `n` to keep it on. Only this `y` lets the station transmit again.
8. Do the missing transmit steps on the STEPS screen (SETTINGS, then STEPS). DUMMY LOAD and FIRST ON AIR are there.
   The bench key and the PTT line step are not: in Station Setup, select "Test the transmitter into the dummy load".
   FIRST ON AIR is possible only after them.

Each start of the message core turns radio silence on, also when it was off before. It stays on when the start of the
programs fails. The setup never turns it off. The automatic permissions go off with it: give them again when you need
them. Messages and settings do not change. While the practice (TRAINING) is on, the setup starts nothing, because it
cannot then turn on the radio silence of the real station.

| Order | Unit | Function |
| --- | --- | --- |
| Must run before | `gale-rx.service` | The station controller. The setup does not start it. `gale-key` takes no order until it finds it |
| 1 | `gale-key.service` | Controls the PTT line |
| 2 | `gale-key-approver.service` | Records the transmit steps. It must run after `gale-key` |
| 3 | `gale-appa-tx.service`, if installed | Makes the audio of STANAG 5066 data. It keys nothing |

- The commands are one `sudo systemctl start` and one `sudo systemctl enable` with these units. A repeated installation
  or an update keeps this state.
- At a start of the computer, `gale-key.service` starts after `gale-rx.service` (`After=`). `gale-rx.service` waits at
  most 60 s for the sound card of the radio. `gale-key` tries the PTT port again each 2 s when the port comes late. If
  the controller does not run when `gale-key` starts, `gale-key` takes no order until it starts again.
- The setup writes no transmit marker and does no transmit step. The steps that were done before stay valid. Radio
  silence holds the station, not the missing steps.
- A second Ctrl+C or a closed terminal does not stop the rollback. If a program stays on, the setup tells you to switch
  the radio off.
- A program that ran before is not started again and not stopped. A unit that was enabled before stays enabled.
- A station with its transmitter on a Raspberry Pi does not use this choice.

## Test the transmitter into the dummy load

Station Setup (`scripts/station_setup.py`) has this choice, not `guided_setup.py` alone (Alex, 2026-12-30). It is the
one choice of the setup that transmits.

The key is in ARS (the one service table with `keying.step0_bench`), and gale-key keys no service in which the station
has no address. A PTT line changed in SETTINGS on the station screen keys at once. The review of the next
install asks about it; to keep it (choice 1) writes it into `core-settings.conf` and `gale-key.conf`. The core
setting is the one place of the line: the installed `gale-key.conf` keeps the first line only.

1. It reads the station. If your address in ARS is missing, DUMMY LOAD is not confirmed, radio silence is on, the transmit programs are off or another
   key runs, it names that one thing and changes nothing.
2. Only Y after "Transmit the tone now?" keys. The key is `tools/bench_steps.py`'s bench step, through the core's
   `step_prepare` and `step_confirm`, with every gate. Ctrl+C sends the unkey and waits.
3. It asks if the TX light came on for the tone and went off after it. Only Y makes the PTT line step. Any other answer, `stop`, the end of the input or a second Ctrl+C clears an
   earlier PTT line step for both lines (`ptt_line_clear`); if the clear fails, the setup tells the person to switch
   the radio off. The bench key counts for one hour.

## Stop the transmit programs, also at each start

The choice "Stop the transmit programs, also at each start" stops the programs of the table (1 to 3) and disables them.
The station then cannot transmit, also after a restart. To transmit again, use "Make the station ready to transmit".
If a port rule of the computer starts `gale-key` when the USB cable is connected, the setup names the rule.

## Safety

- The setup looks for devices by name only. It opens no port during the search.
- A radio can transmit for a moment when a program opens its port. Before each such step the setup asks if the radio is
  on a dummy load or off. With another answer it opens no port and does not run the installation.
- The setup writes no transmit marker. It starts and enables services only in the choice "Make the station ready to
  transmit". It keys the radio only in Station Setup's choice "Test the transmitter into the dummy load", after a Y. The
  transmit steps are in `gale-tx.md`.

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
- The DUMMY LOAD and FIRST ON AIR steps, and the start of the station controller.
- The removal of an installed radio, and any change to it but
  [the sound card](#the-sound-card-of-an-installed-radio).
- A test with a real radio, a real sound card, real services or a real installation.
