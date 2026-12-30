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
5. Guided setup opens automatically. Supply the station call, service and service
   address. Use the node addresses assigned to you and your peers. Check the
   channels. Select **No transmitter** to set up a station without radio hardware.
   Add contacts or leave the book empty.
6. Review **Your Values** and finish. Check the radio safety question if shown.
   Review the active values and the proposed changes before you type Y to apply.
   A stopped setup keeps the draft. A draft alone does not change the running station.
   If the check reports an unconfirmed draft, review it before you apply it.
7. Restart the computer. Check that radio silence (EMCON) is on. Open **mARScom
   Station Setup** again to see the checks. Leave transmission disabled during setup.

## Edit or check

First, check that radio silence is on and close other address book editors.
Open **mARScom Station Setup** from the desktop menu or run
`~/.local/bin/marscom-setup --edit`. On the dedicated monitor, use Ctrl+Alt+F2
and sign in as the station user. The editor shows active values and lists the
saved choices under **Your Values**. Select a row to edit it, then finish and review.
A station call already in use stays in use. For details see [guided setup](guided-setup.md).

Review **Keep** and **Remove** carefully. The editor uses the previous install
record and the live address book. It preserves contacts added on the station
screen. A changed or ambiguous entry can stop the edit. Reopen setup and compare
the live and saved entries. If you remove the last managed peer, confirm removal
of its installed list. A later reinstallation can restore an entry still in the draft.

The user service `marscom-check.service` checks the station at startup. To repeat
the check, run `~/.local/bin/marscom-setup --check`. It compares the installed
program record, service status, radio silence, station call, addresses, contacts,
node files, channel plan and selected radio with the saved setup. It sends nothing.
Correct any differences in the editor and check again. If a service is down or the
program record differs, rerun the guided installer in the original release folder.

This check cannot prove reception or hardware keying safety. Those need separate
receiver and supervised bench tests. The setup editor cannot enable transmission.
