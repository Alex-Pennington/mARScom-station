# Setting up your Linux PC

This guide connects your Linux PC to the project's private test network. It works on Linux Mint,
Ubuntu and Debian. You don't need to know Linux. It takes about ten minutes.

You download one file we made for your station and run it once. The file does the rest by itself.

## What you need

1. A PC running Linux Mint 20, Ubuntu 20.04, Debian 11 or newer, connected to the internet.
2. The password you log in to that PC with. On Linux Mint and Ubuntu, the account you made when you
   installed the system can run this setup.
3. Your file, `marscom-setup.sh`. You download it from your status page in Step 1. Don't share it: it
   holds your station's key to our network. If you lose it, use the **Message us** box on your status
   page to ask for a new one. Our reply shows on the same page.

## Step 1: Download your file

1. Unplug your radio's USB cable from the PC. Setup turns off a program that probes serial ports.
   Until that is done, nothing must probe the radio's port.
2. Open your status page in the PC's web browser and download `marscom-setup.sh`. The browser saves it
   in your `Downloads` folder.
3. If the browser saved it under a slightly different name, such as `marscom-setup(1).sh`, that is
   fine. Use that name in Step 2 instead.

## Step 2: Run it

1. Open a terminal. A terminal is a window where you type commands. On Linux Mint and Ubuntu, press
   **Ctrl+Alt+T**. Or open the menu, type `Terminal`, and press Enter.
2. Type this and press Enter, to go to your Downloads folder:

       cd Downloads

3. Type this and press Enter:

       sudo bash marscom-setup.sh

4. When it asks for your password, type the one you log in with and press Enter. The screen shows
   nothing while you type it. That is normal.
5. Wait a few minutes. The PC prints lines that start with `marscom-setup:`, and a lot of installer
   text between them.
6. It has worked when the last line is `marscom-setup: done`. Restart the PC once to finish.
7. Plug your radio's USB cable back into the PC.

If the last line says something else:

- `marscom-setup: refused: ...` means it changed nothing, and the line says why. It runs only on Linux
  Mint 20, Ubuntu 20.04, Debian 11 or newer. It also stops if your PC already has a private network,
  a remote login program or an account named `marscom` of its own that it must not touch. Copy that line into the **Message us** box on your status
  page and we will help.
- `marscom-setup: FAILED: ...` usually means the PC lost the internet. Check the connection, then type
  the `sudo bash marscom-setup.sh` line again. Running it again is always safe.

## Step 3: Check that it worked

1. Open your status page. When the setup has worked, it shows your station as connected.
2. If it still shows not connected after you restarted the PC, restart it once more, wait a few
   minutes, and look again.
3. If it still shows not connected, use the **Message us** box on your status page. Tell us what you
   tried and what the last line said. Only we read it, and our reply shows on the same page.
4. If you found a bug and you're happy for it to be public, use **Report a bug on GitHub** on the same
   page. You need a GitHub account.

The file stays in your Downloads folder. It holds your station's key, so keep it private. You can
delete it once setup has worked.

## What it changes on your PC

- It adds an account named `marscom` that we use to run our tests. It has no password.
- It makes that account an administrator: it can use `sudo` without a password.
- It lets that account use your radio's serial port and your PC's sound devices.
- It installs the remote login program (OpenSSH) if your PC doesn't have it yet. It turns on remote
  login for `marscom` only with our key. Your own accounts keep the login they had.
- If it installs OpenSSH itself, remote login accepts keys only, never passwords.
- It connects your PC to the project's private network, every time the PC starts. Your other
  networks and private networks are not touched.
- If your firewall (ufw) is on, it adds one rule: remote login to this PC from our private network only.
  Nothing else is opened.
- It installs the SDR software (`rtl-sdr`) and lets `marscom` use your SDR dongle. It turns off the TV
  driver for the dongle, so the dongle no longer works as a TV tuner.
- It turns off ModemManager, a program that probes serial ports and could key your radio. A USB
  mobile-broadband (4G) modem needs that program, so such a modem stops working.

Your own user, your passwords and your settings are not touched.

## For us: what the file does

    tools/tester_card.py render LABEL --pc --wg-conf FILE --pubkey FILE [--out DIR]

This writes `DIR/marscom-setup.sh`, mode 0600, from `marscom-setup.sh.in` and the steps it shares with
the Pi card, `deploy/tester-card/common.sh.in`. It takes the same inputs and makes the same refusals as
the Pi card (`deploy/tester-card/README.md`). With no `--out`, it writes into `card-<UTC>/` in the
station's instance. The owner runs it once by hand, under any file name, and a rerun is safe. It sets
up the Pi card's six things, without the Pi's boot steps (no cloud-init, retry unit, reboot or
self-delete).

It changes nothing until every check passes:

- exit 2: not root, not bash, or an os-release whose ID or ID_LIKE names neither debian nor ubuntu.
  Also a release older than Debian 11, Ubuntu 20.04 or Linux Mint 20, or an `sshd_config` with no
  `Include` of `sshd_config.d`, which would ignore the drop-ins.
- exit 3: a `marscom` WireGuard config without this setup's first-line mark, a `marscom` interface or
  NetworkManager connection that is not ours, or an ssh server other than OpenSSH (dropbear, tinysshd,
  lsh, or another listener on port 22). Also a user `marscom` that is not ours. Ours has the GECOS
  `MARSCOM tester access`. The earlier card's `marscom` has an empty GECOS, is in `plugdev` and holds
  saga's key; it counts as ours and gets marked.

When the PC had no OpenSSH, `sshd_config.d/00-marscom-no-passwords.conf` sets `PasswordAuthentication
no` and `KbdInteractiveAuthentication no` for every account. It is written before the install, so sshd
never starts without it. When OpenSSH was already there, its settings are left alone. The tunnel config
is moved in only when it differs, and wg-quick restarts only then, or when the
tunnel is down. sshd is reloaded, which keeps open sessions. On a socket-activated system (Ubuntu
22.10 and later, Mint 22), `ssh.socket` is left as it is. ufw is the only firewall it reads. When ufw
is active, it adds `ufw allow in on marscom to any port 22 proto tcp comment marscom-setup`, and the
template's step 7 says why that rule and nothing else. `tests/test_tester_card.py` runs the rendered
file against a scratch root, with the system commands stubbed.
