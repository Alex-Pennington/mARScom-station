# Station UPS and shutdown (#129)

Use one NUT-supported USB UPS (`usbhid-ups`) per terminal. Size it for at least ten
minutes with the terminal, network switch and, on Har, the 857Draws Pi. Leave the
13.8 V supply and radios off the UPS. Record the unit in the RF gear inventory.
Set firmware AC recovery to power on when AC returns. Verify that the Pi boots
when UPS output returns.

## Engineering installation

Install the matching gale-rx, radio_head and kiosk build. On Gangleri reinstall
gale-key from this revision first. It checks the shutdown marker and still
starts after gale-rx. Install on each host with `sudo scripts/install_gale_power.sh UID MOUNT`,
substituting the numeric station user's UID and the store's systemd mount unit name (default
`srv-greybeard-store.mount`). Use the UID that owns the scanner and LQA user
services. The installer enables the service for the next boot. The default provider
is none and cannot request a stop.

The gale-power unit runs as root so it can stop system services in sequence
and request host poweroff. Root can already read gale-key status and connect
to the unkey socket. The installer leaves the keyer's socket permissions and
controller checks intact. The scanner and writer helpers still run as the
station user. On Har, the existing SSH account on the Pi needs noninteractive
sudo permission for exactly
`/usr/bin/systemctl poweroff`. Ordinary gale-rx restarts leave the Pi up.

Run NUT's driver and upsd locally. Disable upsmon and any other automatic
shutdown owner. Require a driver with writable `ups.delay.shutdown` and
`shutdown.return` support. Check the accepted delay and return-on-AC behavior
on the selected hardware. Restrict the local NUT account to SET and the
shutdown.return instant command. Provision its username and password as two
lines in a root-only credential file outside the checkout. Use a systemd
drop-in for gale-power.service, replacing station with the configured UPS name.

```ini
[Service]
LoadCredential=nut:/etc/greybeard-ale/nut-power
Environment="GALE_POWER_OPTIONS=--nut station --delay 120 --floor 300"
```

After a planned boot check the service journal, the controller's `status.power`
and the kiosk. The core serves only the public status directory at
`/power/status.json` through a read-only bind mount. Adjust the appliance-core
drop-in for a nondefault web root. Confirm both user-service stop helpers are
active. After the key wait and UPS restart request, gale-power issues
synchronous stop requests in this order.

1. Stop the kiosk within 10 seconds.
2. Allow the core 90 seconds to close the message store and station log.
3. Stop gale-rx and the scanner together within 30 seconds.
4. Stop LQA and the store mover together within 30 seconds.
5. Stop gale-key last within 15 seconds.

Each group includes any corresponding user-service helper. On failure or
timeout gale-power logs a warning and moves on. The host poweroff request
follows the final group and systemd handles the store unmount. The core
owner must verify message store and station log close on SIGTERM in
phoenix_nest_mars.

## What the operator sees

The service polls every two seconds. No UPS appears only on HEALTH. On battery
the line gives percent and estimated minutes. Restore before two minutes
clears the timer. Three failed reads give UNKNOWN. Check the UPS link and
journal if this persists. Unknown power cannot initiate a shutdown.

At two minutes on battery, below five minutes remaining, or on the battery's
low flag, the shutdown indication latches. Even if AC returns, let shutdown
finish. No new key starts. The countdown shows the remaining UPS shutdown grace
period of up to 120 seconds. The station can stop as soon as it is unkeyed.
Short runtime triggers immediate unkey with up to
two seconds for confirmation. The stop budget is 205 seconds. The UPS output
cut is requested 220 seconds after arming, before the host poweroff request.
If arming fails, the host still stops. Check the journal and arrange a manual
restart if needed. Never clear the shutdown marker during a shutdown.

## Acceptance

- Run `python3 -I tools/agent_walk.py t1 --power` in the checkout. This uses the
  guarded stub station and a recorder. It does not contact a UPS or reboot.
- Before stopping the monitor, [check the station root disk](test-procedure.md#first-send-on-the-real-kiosk-row-33).
  Rehearsal refuses encrypted or unverifiable roots before simulation. An encrypted station
  needs a person at the host to enter the disk passphrase after reboot.
  On a plain root during an attended maintenance window on mains, stop gale-power.service,
  then run `sudo python3 -I /usr/local/lib/greybeard-ale/gale_power.py --station-rehearsal`.
  **This reboots the terminal.** It simulates mains, battery, restore and low
  battery. It leaves UPS output and the Pi up. Confirm service recovery and
  the power line after boot. If aborted before shutdown, restart the monitor.
- With each fitted UPS, arrange one attended real mains pull per terminal.
  Record the indication, key refusal, ordered stops, Har Pi stop, UPS cut,
  unattended return on AC, intact stores and logs, and normal station status.
  The simulation cannot prove these hardware and firmware behaviors.
