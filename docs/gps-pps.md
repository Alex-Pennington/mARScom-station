# GPS PPS clock check

This setup measures how far Gangleri's clock is from true UTC.
Target: about 0.1 ms.

It only measures. It never changes the system clock.

## What it is

- A u-blox GPS sends a pulse (PPS) at the start of each UTC second.
- An Arduino UNO R4 Minima times that pulse with a hardware timer.
- Gangleri talks to the Arduino over USB about 20 times a second.
- `tools/gps_pps.py` works out: host clock minus UTC.
- With no PPS, it times the start of each NMEA burst instead.
  That is a weaker mark. See "Without PPS" below.

## Parts

- Arduino UNO R4 Minima (already on Gangleri, USB).
- A u-blox GPS breakout (NEO-6M, NEO-M8N or similar) **that has a PPS pin**.
  Some cheap boards only drive an LED with it.
- A 74AHCT125 (or 74HCT125) level shifter chip, or a small board with one.
- A GPS antenna with a sky view.

## The board in use has no PPS pin

The GPS board on Gangleri now has no PPS pin.
Its pulse only drives an LED on the board.
Until the pulse is tapped, the tool runs on the NMEA mark alone.

## Tapping the pulse

- The u-blox module's own pulse pad is **pin 3, TIMEPULSE**,
  on both NEO-6 and NEO-M8 modules
  (NEO-6 datasheet GPS.G6-HW-09005-E, Figure 2;
  NEO-M8 datasheet UBX-15031086, Figure 2).
  Check the module family printed on the module before you solder.
- Easier: the board's pulse LED. Find its series resistor.
  Tap the resistor end that goes to the module, not the LED end.
  (Common board layout, not from a datasheet: trace it with a meter first.)
- Wire the tap through the level shifter (2A -> 2Y) to **D2**.
- Check: `device.d2_rises_last_s` in status.json becomes `1`.
- Some boards only pulse after a fix. That is a guess for the board you have.

## Wiring

| GPS pin | Goes to | Note |
|---|---|---|
| VCC | Arduino 5V | if the breakout has its own 3.3 V regulator (most do) |
| VCC | Arduino 3.3V | only for a bare module with no regulator |
| GND | Arduino GND | |
| TX | shifter in 1A, out 1Y -> Arduino D0 | NMEA, 9600 baud |
| PPS | shifter in 2A, out 2Y -> Arduino D2 | the timing pulse |
| RX | not connected | see "GPS RX" below |

Shifter chip: power it from Arduino 5V and GND.
Tie 1OE and 2OE to GND. Tie the unused inputs 3A and 4A to GND.

## Why a level shifter

From the datasheets:

- The Minima runs its chip at 5 V
  (Arduino ABX00080 datasheet, "Pin Voltage").
- The RA4M1 reads a pin as high only from 0.8 x VCC = **4.0 V**
  (RA4M1 datasheet R01DS0355EJ0110, Table 2.4).
- A u-blox output high is at least VCC - 0.4 V, and its VCC is 3.6 V max
  (NEO-M8 datasheet UBX-15031086 Tables 9-10; NEO-6 GPS.G6-HW-09005-E Table 10).
  So it gives about 3 V. That is below 4.0 V.
- The 74AHCT125 at 5 V reads high from 2.0 V and outputs about 5 V,
  with under 9 ns of delay (TI SCLS264R).

No Minima pin avoids this.

D0 may read 3.3 V NMEA without a shifter on some boards.
That is outside the datasheet. Do not count on it for PPS.

## GPS RX

- The Arduino's TX (D1) is 5 V. The u-blox RX pin is 3.6 V max.
- So the firmware never drives D1. It stays off (high impedance).
- The wire from D1 to GPS RX is to be removed.
  No u-blox setup is sent. Its defaults are used (9600 baud, 1 Hz).

## Flash the Arduino

Build on saga:

    arduino-cli compile --fqbn arduino:renesas_uno:minima \
      --build-path build/gps_pps_r4 firmware/gps_pps_r4

Copy `build/gps_pps_r4/gps_pps_r4.ino.bin` and saga's own
`~/.arduino15/packages/arduino/tools/dfu-util/0.11.0-arduino5/dfu-util`
to `~/gps-pps/` on Gangleri. That dfu-util is a static binary: nothing to install.

On Gangleri, check that nothing has the port open, then flash:

    sudo -n fuser -v /dev/ttyACM0
    cd ~/gps-pps
    sudo -n ./dfu-util --device 0x2341:0x0069,:0x0369 \
      -D gps_pps_r4.ino.bin -a0 -Q

It ends with `Done!`. The board comes back as `/dev/ttyACM0`.

## Run it

From a fresh ssh login on Gangleri:

    python3 -I ~/greybeard-ale/tools/gps_pps.py

It writes:

- `local/gps/status.json`, replaced once a second
- `local/gps/offsets.jsonl`, one line a minute

Options:

- `--nmea-latency-ms MS`: claim a UTC offset from NMEA alone,
  using MS as the receiver's delay. Unset: no claim is made.
- `--nmea-latency-unc-ms MS`: how wrong that delay may be (default 10).

The port needs the `dialout` group. `mint` joined it on 2026-11-22.
A process started before that cannot open the port: an old ssh login,
or a user manager that has run since before then.
A user unit gets its groups from the user manager, not from your login.
Check the manager with:

    grep Groups /proc/$(pgrep -u mint -x systemd | head -1)/status

`20` (`dialout`) must be in the list. A reboot restarts the manager with it.

ModemManager runs on Gangleri. It may poke the port for a few seconds
after the board is plugged in. The firmware and the tool ignore it.

## Run it as a service

On Gangleri the reader runs as the user unit `gps-pps.service`.
It is enabled, so it starts again after a reboot (lingering is on for `mint`).
Install it from saga:

    scripts/install_gps_unit.sh            # --host gangleri is the default

The unit runs `python3 -I ~/gps-pps/gps_pps.py --out-dir ~/gps-pps/out --quiet`
at `Nice=19`, appends its output to `~/gps-pps/out/log.txt`,
and restarts 30 s after a failure.
Copy `tools/gps_pps.py` to `~/gps-pps/gps_pps.py` first.

The installer:

- stops if the user manager lacks the `dialout` group (see "Run it");
- stops a hand-started reader named by `~/gps-pps/out/pid`, and removes the file;
- stops if any other `gps_pps.py` of `mint` still runs, so two readers never hold ttyACM0;
- enables and starts the unit, then prints its state, pid and nice value.

To see the unit file without touching Gangleri:

    scripts/install_gps_unit.sh --render DIR

Day to day, on Gangleri:

    systemctl --user status gps-pps
    systemctl --user restart gps-pps
    systemctl --user stop gps-pps

Do not use `scripts/gps-pps-start.sh` while the unit runs. It does not know about
the unit and would start a second reader on the same port.

Without the unit (low priority, ends at the next reboot):

    nohup setsid nice -n 19 python3 -I ~/greybeard-ale/tools/gps_pps.py \
      --out-dir ~/gps-pps/out --quiet >>~/gps-pps/out/log.txt 2>&1 </dev/null &
    echo $! > ~/gps-pps/out/pid

Stop it with `kill $(cat ~/gps-pps/out/pid)`.

## Check it works

Look at `local/gps/status.json`.

| Field | Good value |
|---|---|
| `fix` | `true` |
| `sats` | 4 or more |
| `device.d2_rises_last_s` | `1` (the PPS reaches D2) |
| `pps_age_s` | under 3 |
| `host_minus_utc_ms` | a number, within about 50 ms of the NTP offset |
| `uncertainty_ms` | well under 0.1 |
| `asym_bound_ms` | about 0.2 to 0.5 |

What the numbers mean:

- `host_minus_utc_ms`: host clock minus UTC.
  It is the median over the PPS edges of the last 10 s.
- `uncertainty_ms`: the scatter between those edges.
- `asym_bound_ms`: half of the fastest USB round trip.
  If the USB delay were all one way, the error could be this big.
  The real error is within `uncertainty_ms + asym_bound_ms`.
- `device_ppm`: how fast the Arduino clock runs.
  It is checked against GPS when there is a fix, and against the host when not.

If `host_minus_utc_ms` is near +1000 or -1000, the pulse has been paired
with the wrong second. Report it.

Without PPS (the board in use today):

| Field | Expect |
|---|---|
| `source` | `null` (or `"nmea"` with `--nmea-latency-ms`) |
| `nmea.mark` | `"start_bit"` |
| `nmea.byte_minus_start_us` | about 1000 |
| `nmea.host_minus_nmea_ms` | a number (measured 62-71 ms on 2026-11-22) |
| `nmea.jitter_1min.std_ms` | a few ms (measured 1.7-2.9 ms) |

With no GPS attached: `fix` is `false` and `host_minus_utc_ms` is `null`.
`device.exchanges` still counts up, because the USB exchange keeps working.

## Without PPS: the NMEA mark

The GPS sends one burst of text each second, after the top of the second.
The firmware marks the first start bit of each burst.
It watches the D0 pin level, so no wiring change is needed.

What the mark is:

- `start_us`: the first low level on D0 after 100 ms of quiet.
  It is late by up to one loop gap (`device.loop_max_us`, about 0.2-0.4 ms).
- `byte_us`: the first byte in the UART buffer.
  It is one character later (10 bits, 1.04 ms at 9600 baud).
  `nmea.byte_minus_start_us` shows the gap; it should be about 1000.

What `host_minus_nmea_ms` is:

- host clock at the burst start, minus the second the burst names.
- It is (host minus UTC) **plus** the receiver's NMEA delay.
- The delay is unknown without PPS. So no UTC offset is claimed from it,
  unless you set `--nmea-latency-ms`.

Good for:

- A relative clock: how steady the host clock is, second to second.
  `nmea.jitter_1min` and `nmea.jitter_10min` give the scatter.
- Finding a jump in the host clock.
- Checking the WWV timing for drift, not for its absolute offset.

Not good for:

- Absolute UTC to 0.1 ms. The receiver's NMEA delay can be tens of ms,
  and can change with load, satellites and firmware.
- Anything where the board's sentence set changes (more text, later RMC).

When PPS is tapped, the tool measures the NMEA delay by itself:
`nmea.latency_measured` (mean, std) in status.json,
and `nmea_latency_mean_ms` in offsets.jsonl.

A tighter NMEA mark (option, not built): jumper D0 to D3.
D3 is the timer's second capture input (GTIOC1B).
The hardware would then latch the start bit, with no loop delay.
This needs firmware work, and D3 must not float when no jumper is fitted.

## Line protocol (USB)

| Direction | Line |
|---|---|
| host -> Arduino | `T <id>` |
| Arduino -> host | `R <id> <rx_us> <tx_us>` |
| host -> Arduino | `V` |
| Arduino -> host | `I gps_pps_r4 <version> tick_hz=48000000` |
| Arduino -> host | `P <gps_unix> <edge_us> <fix> <sats> <period_us>` at each pulse |
| Arduino -> host | `N <gps_unix> <start_us> <byte_us> <fix> <sats>` at each NMEA burst |
| Arduino -> host | `O <bytes> <dur_us> <sentence ids...>` one burst in 60 |
| Arduino -> host | `S <now_us> <fix> <sats> <nmea_age_ms> <pps_count> <glitches> <nmea_bad> <dropped> <d2_rises> <d2_high_pct> <loop_max_us>` once a second |

All times are the Arduino's own microsecond counter.

## Tests (no hardware)

    python3 -I tests/test_gps_pps_firmware.py
    python3 -I tests/test_gps_pps_host.py

- The first one builds the NMEA and pulse code with g++ and checks it.
  If arduino-cli is installed, it also compiles the sketch.
- The second one runs the tool against a simulated Arduino on a pty.
  The simulation adds USB jitter, a clock rate error and a known offset.
  The tool must find that offset to within 0.2 ms.
  It also checks the NMEA mark: no PPS, an assumed delay,
  and PPS present with the delay measured.

## Earlier code

- `phoenix-wwv` has no GPS code.
- Alex's `phoenix-sdr-utils` has a GPS reader (`gps_serial.c`).
  It reads NMEA text on Windows, with a fixed 302 ms delay.
  It uses the NMEA send as the time mark, like the fallback here.
  Its code does not fit (Windows only, a fixed delay), so none is reused.
- `ddrown/usb-gps` and `ddrown/stm32-cdc-pps` do the same job on STM32.
  They have no licence, so only the idea is shared. No code is copied.
- The date maths in `nmea.h` is H. Hinnant's public-domain `days_from_civil`.
