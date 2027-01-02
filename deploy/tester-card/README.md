# Setting up your Raspberry Pi

This guide connects your Raspberry Pi to the project's private test network. You don't need to know
Linux. It takes about an hour, and most of that is waiting.

You will put Raspberry Pi's own system on a memory card, add one file we made for your station, and
start the Pi. The file does the rest by itself.

## What you need

1. A Raspberry Pi 3, 4, 5 or Zero 2 W. The system this guide uses runs on those models.
2. The Pi's power supply.
3. A microSD card of 16 GB or more. Everything on it will be erased.
4. A card reader, if your computer has no slot for the card.
5. A computer running Windows, macOS or Linux, to prepare the card.
6. A way for the Pi to reach the internet: a network cable from your router, or your Wi-Fi name and
   password.
7. Your file, named `vendor-data`. Download it from your status page. The page gives it to you once
   only, so keep it somewhere safe. Don't share it: it holds your station's key to our network. If
   you lose it, use the **Message us** box on your status page to ask for a new one. Our reply shows
   on the same page.

## Step 1: Put Raspberry Pi OS on the card

Raspberry Pi Imager is Raspberry Pi's free program for this. It downloads the system and writes it to
the card.

1. Download Raspberry Pi Imager from https://www.raspberrypi.com/software/ and install it.
2. Put the microSD card in your computer.
3. Open Imager. On the screen "Select your Raspberry Pi device", click your Pi model. Click
   **Next**.
4. On "Choose operating system", click **Raspberry Pi OS (64-bit)**. Click **Next**. Don't pick any
   entry with "Legacy" in its name: our file doesn't work on those.
5. On "Select your storage device", click your microSD card. Check that its size matches your card,
   so you don't erase another drive. Click **Next**.
6. Imager now asks for your own settings, one screen at a time. They are yours to choose, and our file
   never changes them. Click **Next** after each one.
7. On "Hostname", type a name for your Pi. Use only letters, numbers and hyphens.
8. On "Localisation", choose your nearest capital city. Imager suggests your time zone and keyboard
   from it.
9. On "User", type a username and a password for yourself. Write them down. This is your account on
   the Pi, and you need the password for the fallback at the end of this guide.
10. On "Wi-Fi", type your Wi-Fi name and password. If the Pi will use a network cable, leave the boxes
    empty.
11. On "Remote access", do as you like. Our setup doesn't need it. If Imager shows more screens, such
    as "Raspberry Pi Connect", those are your choice too.
12. On "Write image", check your choices and click **Write**. Imager warns that it will erase the
    card. Click **I understand, erase and write**.
13. Wait. Writing and checking the card takes several minutes. Don't remove the card while it runs.
14. When Imager shows "Write complete!", click **Eject** if it is offered. Imager may already have
    ejected the card for you. Close Imager.

## Step 2: Add your file to the card

1. Take the card out of your computer and put it back in. Your computer now shows a drive named
   `bootfs`. This is the small part of the card that Windows, macOS and Linux can all read.
2. Find the `bootfs` drive:
   1. On Windows, open File Explorer and click **This PC**. The drive is listed as `bootfs` with a
      drive letter.
   2. On macOS, look in the Finder sidebar, under Locations, or on your desktop.
   3. On Linux, open your file manager. The drive appears in its side panel as `bootfs`.
3. Windows may also say that a drive must be formatted before you can use it. Click **Cancel**. That
   is the other part of the card, which Windows can't read. Never format it.
4. Copy your `vendor-data` file onto the `bootfs` drive. Drag it there, or copy and paste it. Put it
   straight on the drive, not inside a folder.
5. Check the file's name. It must be exactly `vendor-data`, with nothing after it. A browser may have
   saved it as `vendor-data.txt` or `vendor-data(1)`. If so, rename it to `vendor-data`.
6. Windows hides the end of file names. To see the full name in File Explorer, turn on **File name
   extensions**. On Windows 11 it is under **View**, then **Show**. On Windows 10 it is a checkbox on
   the **View** tab. If Windows warns that changing the extension might make the file unusable,
   click **Yes**.
7. On macOS, select the file in Finder and choose **File**, then **Get Info**. The full name is under
   **Name & Extension**.

## Step 3: Eject the card

Eject the card before you pull it out. Otherwise the file may not finish copying.

1. On Windows, right-click the `bootfs` drive in File Explorer and click **Eject**.
2. On macOS, click the eject symbol next to `bootfs` in the Finder sidebar.
3. On Linux, click the eject symbol next to `bootfs` in your file manager.
4. Wait until the drive disappears, then take the card out.

## Step 4: Start the Pi

1. Unplug your radio's USB cable from the Pi. Setup turns off a program that probes serial ports.
   Until that is done, nothing must probe the radio's port.
2. Put the card in the Pi.
3. If you use a network cable, plug it into the Pi and your router.
4. Plug in the Pi's power supply. The Pi starts by itself.
5. Leave it for about 15 minutes. It installs the software it needs from the internet and connects to
   our network. At the end it restarts once by itself. The 15 minutes includes that.
6. Plug your radio's USB cable back into the Pi.

## Step 5: Check that it worked

1. Open your status page. When the setup has worked, it shows your station as connected.
2. If it still shows not connected 30 minutes after you powered on, check the Pi's network. Is the
   cable plugged in at both ends, or is your Wi-Fi name and password right?
3. Turn the Pi off and on again once: unplug the power, wait ten seconds, plug it back in. Wait 15
   minutes and look again.
4. If it still shows not connected, use the **Message us** box on your status page. Tell us what you
   tried. Only we read it, and our reply shows on the same page.
5. If you found a bug and you're happy for it to be public, use **Report a bug on GitHub** on the same
   page. You need a GitHub account.

## A Pi that is already running

Use this if your Pi already runs Raspberry Pi OS and you don't want to erase its card. You run the
same file yourself instead.

1. Unplug your radio's USB cable from the Pi.
2. Get the `vendor-data` file onto the Pi. Either:
   1. Copy it onto a USB stick, plug the stick into the Pi, and copy the file from the stick into your
      home folder with the Pi's file manager.
   2. Or, if you haven't downloaded it yet, open your status page in the Pi's browser and download it
      there. The browser saves it in your `Downloads` folder.
3. Check the name is exactly `vendor-data`, as in Step 2 above. Rename it if it isn't.
4. Open a terminal on the Pi. A terminal is a window where you type commands. On the desktop, open
   **Terminal** from the Pi's menu. If your Pi has no desktop, you are already at a terminal once you
   log in.
5. Go to the folder that holds the file. If it is in your home folder, you are already there. If the
   browser saved it in Downloads, type this and press Enter:

       cd Downloads

6. Type this and press Enter:

       sudo bash vendor-data

7. If the Pi asks for a password, type your own and press Enter. The screen shows nothing while you
   type it. That is normal.
8. Wait a few minutes. The Pi prints lines that start with `marscom-card:`, and a lot of installer
   text between them.
9. It has worked when the last line is `marscom-card: done`. The file deletes itself when it is done.
   Then restart the Pi once. Choose **Reboot** from the Pi's menu, or type `sudo reboot` and press
   Enter.
10. If it prints `marscom-card: no network after 15 minutes`, the Pi can't reach the internet. The
    file stays where it is. Connect the Pi. Then type the `sudo bash` line at the end of the message
    and press Enter. It names your own folder.
11. Plug your radio's USB cable back into the Pi. Check your status page as in Step 5.

## What it changes on your Pi

- It adds an account named `marscom` that we use to run our tests. It has no password.
- It makes that account an administrator: it can use `sudo` without a password.
- It lets that account use your radio's serial port and your Pi's sound devices.
- It turns on remote login for that account only, and only with our key.
- It connects your Pi to the project's private network, every time the Pi starts.
- It installs the SDR software (`rtl-sdr`) and lets that account use your SDR dongle.
- If the first start can't finish, for example with no internet, it tries again each time the Pi
  starts, until setup has finished. Then it removes itself.

Your own user, your passwords and your settings are not touched.

You can take back the administrator rights at any time. Open a terminal, as in "A Pi that is already
running" above, type this and press Enter:

    sudo rm /etc/sudoers.d/marscom

We can then still log in and run tests, but we can't change your Pi's system. Running the
`vendor-data` file again gives the rights back.

## For us: what the file does

An alpha tester with a Raspberry Pi gets one file, `vendor-data`, made for his station. He adds it to
the SD card after Raspberry Pi Imager writes Raspberry Pi OS. At the end of the first boot it sets up
six things on the Pi and changes nothing else:

- ModemManager is masked, so its port probe cannot key the radio through RTS/DTR.
- A user `marscom` with no password, reached only by saga's tester ssh key, in groups `plugdev` (the
  SDR), `dialout` (the radio's serial port) and `audio` (its sound card), with the GECOS
  `MARSCOM tester access`. A group that is missing is made as a system group. A `marscom` that is
  already there and is not ours refuses the card with exit 3, changing nothing. The earlier card's `marscom` has an empty GECOS, is in `plugdev`
  and holds saga's key; it counts as ours and gets marked.
- `sudo` for `marscom` with no password: the drop-in `/etc/sudoers.d/marscom` (0440,
  `marscom ALL=(ALL) NOPASSWD:ALL`), written under a name sudo skips, checked with `visudo -cf`, and
  moved into place only when the check passes. When it fails, the checked copy is removed, so a broken
  drop-in never lands, and the card says so and goes on; `marscom` is not added to group `sudo`. A run again replaces the drop-in in one move. The tester takes the rights back with
  `sudo rm /etc/sudoers.d/marscom`, and a run of the card again restores them.
- openssh-server, with `marscom` by key only. Every other account keeps the ssh login it had.
- wireguard-tools, and the station's tunnel `/etc/wireguard/marscom.conf` (0600, root), up at every
  boot as `wg-quick@marscom`.
- rtl-sdr (`rtl_test`, `rtl_sdr`, `rtl_power`). Its udev rules give the dongle to `plugdev`, and its
  blacklist of the `dvb_usb_rtl28xxu` driver takes effect at the next boot.

The hostname, Wi-Fi, locale and the tester's own user stay his, set in Imager as he likes. When the
file has run, it deletes itself from the card.

At first boot it reboots the Pi once, a minute after it is done, so the blacklist takes effect. Run by
hand, it does not reboot and prints `reboot once to finish` before `done`.

cloud-init runs a vendor script once per instance, even when it fails. So when the network or the
install fails at first boot, the script copies itself to `/var/lib/marscom-setup/setup.sh` (0700,
root), deletes the card's copy, and enables `marscom-setup.service`, a oneshot unit after
`network-online.target` with `ConditionPathExists` on that copy. The unit runs it at every boot until
it succeeds. Then it disables and removes the unit and the copy, and does the one reboot. A marker,
`/var/lib/marscom-setup.rebooted`, keeps it from rebooting twice. Run by hand, a failure prints the
path the file ran from, to run it again.

## Making the file (saga)

    tools/tester_card.py render LABEL --wg-conf FILE --pubkey FILE [--out DIR]

`--wg-conf` is the station's WireGuard client config. `--pubkey` is saga's tester ssh public key.
The tool writes `DIR/vendor-data`, mode 0600, and prints only its path and sha256. With no `--out`,
DIR is `card-<UTC>/` in the station's instance. It refuses a wg
config that is not one `[Interface]` (PrivateKey, Address, MTU) and one `[Peer]` (PublicKey,
Endpoint, AllowedIPs, PresharedKey, PersistentKeepalive). It refuses the hooks, which run as root,
and `DNS`, which needs resolvconf, which Raspberry Pi OS does not ship. The tester VPN reaches the
droplet only, so every AllowedIPs entry must be a host route (/32, /128) or lie inside the Address
prefix, the pool. The site's config gives a /32 Address, so only host routes pass, and a full tunnel
(0.0.0.0/0, ::/0) never does. It also refuses a pubkey file
that is not exactly one ssh public key. The tunnel config is the only secret in the file. Send it to
the tester as a secret, and delete DIR once he has it.

The template is `vendor-data.in`. Its steps 1 to 3, which the Linux PC's setup (`deploy/tester-pc/`)
shares, are in `common.sh.in`. `tests/test_tester_card.py` runs the rendered file against a
scratch root with the system commands stubbed.

## Why `vendor-data`

Current Raspberry Pi OS (Trixie) runs cloud-init with the NoCloud source seeded from the boot
partition: `user-data`, `meta-data`, `network-config` and, if present, `vendor-data`. Imager's OS
customisation rewrites `user-data` and `meta-data` there. A second `user-data` would either replace
the tester's settings or be replaced by them. A cloud-config `vendor-data` is merged under Imager's
`user-data`, and loses any key both of them set (`runcmd`, `packages`, `user`, `ssh_pwauth`).
A `vendor-data` that is a shell script is not merged at all. cloud-init's `scripts_vendor` module
runs it once, in the final stage after the network is up, and Imager never turns vendor-data off.
Sources:

- Imager's write path, `user-data`/`meta-data` on the FAT partition:
  https://github.com/raspberrypi/rpi-imager/blob/v2.0.12/src/downloadthread.cpp (lines 2825-2857)
- Imager's `user-data` keys:
  https://github.com/raspberrypi/rpi-imager/blob/v2.0.12/src/customization_generator.cpp (lines 704-1019)
- Which format each image uses: https://github.com/raspberrypi/rpi-imager/blob/v2.0.12/doc/os_customisation_formats.md
  and https://downloads.raspberrypi.com/os_list_imagingutility_v4.json (Trixie: `cloudinit-rpi`;
  Legacy/Bookworm: `systemd`, which this file does not cover)
- The image's NoCloud seed: https://github.com/RPi-Distro/rpi-cloud-init-mods/blob/pios/trixie/etc/cloud/cloud.cfg.d/99_raspberry-pi.cfg
  and https://github.com/RPi-Distro/pi-gen/tree/master/stage2/04-cloud-init
- cloud-init 25.2 (Raspberry Pi ships `25.2-1~bpo13+1+rpt20`): NoCloud reads `vendor-data`,
  https://github.com/canonical/cloud-init/blob/25.2/cloudinit/sources/DataSourceNoCloud.py and
  `read_seeded` in https://github.com/canonical/cloud-init/blob/25.2/cloudinit/util.py. Vendor-data
  is on by default (`cloudinit/settings.py`) and gated only by `vendor_data.enabled`
  (`cloudinit/stages.py`, `_consume_vendordata`), and its scripts run in `cc_scripts_vendor`.
