# Install or edit a station

Use the release folder on the station computer. Keep that folder in place. The editor
and the startup check run from it. Keep your station values private.

## Check this computer

| Item | Requirement |
| --- | --- |
| Computer | x86-64 with systemd, Python 3 and a local user who can run sudo |
| Operating system | Linux Mint 22.3 or Ubuntu 24.04 |
| Free space | At least 3 GiB in the home filesystem before installation |
| Local browser | Either system. Keep the desktop and open http://127.0.0.1:4101/ on the station. |
| Station monitor | Linux Mint with its Chromium package and a connected display. The monitor replaces the desktop at startup. |
| No transmitter | No radio required. Receiving radio signals requires a receiver and its driver. |
| Local USB radio | A supported model, distinct control and push-to-talk ports and a USB sound card with input and output |

The standard installer downloads software. Use a working internet connection or the
package and source mirrors supplied with your release. A Raspberry Pi radio head is
a separate device. The local installer does not configure a remote head.

Keep the radio off or connected to a suitable dummy load. The compatibility check
reads USB device names, properties and sound card information. It never opens a port.

## Install

1. Sign in as the station user. Open a terminal in the release folder.
2. Run `scripts/install.sh --guided`. Do not run this command with sudo.
3. Choose the display and equipment. The installer checks the computer before
   asking to install. If a check fails, correct the reported problem and run the
   command again. Use `--guided --dry-run --screen none` to check only. Add
   `--usb` to check for the local radio interface and audio card.
4. Read the proposed change. Installation disables ModemManager. The monitor
   option also changes startup services. Confirm with Y. Watch stages 0 through 10.
   If a stage fails, keep the radio off. Correct the reported problem. Choose retry
   to check completed stages again and do the missing work. Never skip a test.
   While a long command runs, the screen shows from time to time that the installer
   still works. Do not close the window.
   If you press Ctrl+C while the installer runs, wait. It first checks that transmit
   is locked, reports, and then names the command to start again.
5. Guided setup opens automatically. Supply the station call, service and service
   address. Use the node addresses assigned to you and your peers. Check the
   channels. Select **No transmitter** to set up a station without radio hardware.
   Add contacts or leave the book empty.
6. Review **Your Values** and finish. Check the radio safety question if shown.
   Review the active values and the proposed changes before you type Y to apply.
   A stopped setup keeps the draft. A draft alone does not change the running station.
   If the check reports an unconfirmed draft, review it before you apply it.
7. Restart the computer. Check that radio silence (EMCON) is on. Open **mARScom
   Station Setup** again to see the checks.

A station with no transmitter is now complete.

## Update a station

Keep the station folder of the first installation. You need two values from the person who gives you the update: the
station version and the index version. Put them in place of `STATION_VERSION` and `INDEX_VERSION`.

```sh
cd mARScom-station
git fetch
git checkout STATION_VERSION
export MARSCOM_INDEX_REF=INDEX_VERSION
scripts/install.sh --guided
```

- The computer must have a working internet connection. You need your sudo password.
- An update takes time. On one test machine it took about 20 minutes. This is an example, not a promise.
- sudo can ask for the password again during the build. Stay near the computer.
- Your station values, contacts, settings and waiting messages stay.
- After the installation, restart the computer.
- The station then starts in EMCON (radio silence). To release it, press F11 on the station screen. The question
  gives the number of waiting messages. Read it, then press y.

The two versions belong together. If they do not agree, the installer stops before it changes anything. It names both
versions and gives the lines that correct the fault. If you see this, type those lines. `--check` also names this
fault.

## Make a station with a radio ready to transmit

Do the steps in this order. Before step 1 your radio must be installed: open
**mARScom Station Setup**, select **Radio**, give its values, finish and type Y.

1. Connect the radio to a dummy load. Restart the computer.
2. Open **mARScom Station Setup** again.
3. Select **Make the station ready to transmit**. The setup asks about the dummy load
   first. Then it asks before it starts the programs. The list has this choice only
   when a USB radio that transmits is installed on this computer.
4. On the station screen open **SETTINGS**, then **STEPS**. Do **DUMMY LOAD**.
5. Look at the OUTBOX screen. Cancel each message that you do not want to send.
6. Press F11 on the station screen. Read the question. Press y to turn radio silence
   off. From this time the station can transmit.
7. Open **mARScom Station Setup** and select **Test the transmitter into the dummy
   load**. It makes the bench key and the PTT line step. The STEPS screen does not
   have them: it says "made in Station Setup". See
   [the transmit test](#the-transmit-test).
8. On the STEPS screen do **FIRST ON AIR**. It transmits. Read its question first.

The station is ready when the STEPS screen shows these steps as done. Each start of
the computer turns radio silence on again. To stop the programs that transmit, also
after a restart, select **Stop the transmit programs, also at each start**.

## The transmit test

The radio must be on and on the dummy load. You must see its TX light.

1. The setup says what it will do. If something is missing, it names it and the
   screen or key that corrects it. It changes nothing.
2. Type Y to transmit. The radio sends a 1000 Hz tone for 5 seconds. Another answer,
   or Enter alone, transmits nothing. Ctrl+C cuts the tone.
3. The setup asks if the TX light came on for the tone and went off after it. Type Y
   only if you saw this. The station then records the PTT line step.

If you do not answer Y, the step is not made. The station also clears an earlier PTT
line step, for RTS and for DTR. STEPS then shows it as not made, and the station does
not send a message until this test is good. The same occurs if you type stop or press
Ctrl+C two times at the question. If the setup says that it could not clear the step,
switch the radio off and do not transmit. If the TX light stays on, switch the
radio off. If it did not come on, open **SETTINGS** on the station screen and change
**PTT line** to the other one (RTS or DTR). The station uses it at once. Examine the
plug of the PTT adapter. Then do the test again. The next install asks about the two
PTT lines: choose **1** to keep the line of the station.

This test counts for one hour. Do **FIRST ON AIR** in this time. After that, **STEPS**
shows the bench key as the next step, and you must do the test again. When **FIRST ON AIR** is
done already, you do not need it again.

The test transmits in ARS, the amateur service. The station must have your amateur
call as your address in ARS. If it does not, the setup says which row of the list
to select. Then finish, install, and do the test again.

The list has this choice only when a USB radio that transmits is installed.

## Edit or check

Close other address book editors. Open **mARScom Station Setup** from the desktop menu
or run `~/.local/bin/marscom-setup --edit`. A window that the menu opens stays open until you
press Enter. On the dedicated monitor, use Ctrl+Alt+F2 and sign in as the station user. The editor shows active values and lists the saved
choices under **Your Values**. Select a row to edit it, then finish and review.
A station call already in use stays in use. For details see [guided setup](guided-setup.md).

You can edit with radio silence off. Before your values are installed, the editor asks
you to press F11 on the station screen.

### A value that was changed on the station screen

A contact, your address, your node address, the node addresses of the other stations or
the PTT line can be changed on the station. When your setup has another value, the setup shows both
and asks:

- **1** keeps the one of the station. Your setup takes it.
- **2** uses the one of your setup. It replaces the one of the station.

Nothing changes before you type Y at the end of the review.

### Another sound card for the radio

Select **Radio sound card**. The list has this choice only when a USB radio that transmits
is installed on this computer. Select the card, type Y, then finish and install.

Do not transmit on the air before all these steps are done, in this order:

1. Connect the radio to a dummy load. Restart the computer.
2. Set the receive level and the transmit level on the **RADIO** screen.
3. On the **STEPS** screen confirm **DUMMY LOAD** again.
4. Select **Test the transmitter into the dummy load**. It must pass.

If the setup says that the change is not complete, do not transmit, also not into a
dummy load. Finish and install again.

### The review

The review lists each change that the apply makes, including the station call, the
addresses, the channels, encryption and the radio. Review **Keep** and **Remove**
carefully. The editor preserves contacts added on the station screen. If you remove the
last managed peer, confirm removal of its installed list. A later reinstallation can
restore an entry still in the draft.

### The check

The user service `marscom-check.service` checks the station at startup. The next time
you open the editor or run the check, you see its result. To check now, run
`~/.local/bin/marscom-setup --check`. It compares the installed program record, service
status, station call, addresses, contacts, node files, channel plan and selected radio
with the saved setup. It sends nothing.

At startup radio silence must be on. During operation the check only tells you if it is
on or off.

| The check says | What to do |
| --- | --- |
| The radio is not connected | Connect its USB cables and sound card. Switch it on. Wait one minute and check again. If it still fails, restart the computer |
| The controller stopped | Check the radio interface. Restart the computer and check again |
| A value differs | Open the editor, finish and review |
| The versions do not agree | Do the steps of [Update a station](#update-a-station) |
| The installed files or services differ | Run the guided installer again in the release folder |

This check cannot prove reception or hardware keying safety. Those need separate
receiver and supervised bench tests.

## A radio on a separate Raspberry Pi

The editor says this at its start. You can change the services, addresses, node
addresses, channels and contacts of this computer. You cannot change the radio or the
Raspberry Pi, and you cannot start or stop the transmit programs. Ask the person who
supports your station for these.

## A moved or new release folder

The command, the menu entry and the startup check run from the release folder. If you
moved it, or use a new one, run `scripts/install.sh --guided` in that folder. At the end
the setup asks before it uses the new folder. It does this only when the old folder is
gone. If the old folder is still there, move it away first. A command of another program
is never replaced.
