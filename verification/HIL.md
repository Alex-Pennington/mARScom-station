# Receive-only FT-897D acceptance

The simulator checks the driver, frame allowlist, CAT replies and the tone detector. Only a run in hardware mode on an isolated physical bench counts as hardware evidence. This test does not exercise tuning, transmission, radiated performance or emergency unkeying.

## Before opening the port

Use Linux with pyserial 3.5 and alsa-utils. Isolate the FT-897D from live operations, disconnect the antenna, terminate the radio safely, disconnect PTT and any keying lines physically, disable VOX and prevent transmission independently of software. Some adapters briefly assert control lines when opened. Use an identified CAT-only interface. Stop the bench controller or use a dedicated offline bench. Never share the serial port with a running station.

Manually select DIG and a known dial setting on the bench. Use a shielded, conducted test source to produce a steady 1 kHz tone at the receive audio output. Set the capture level near −20 dBFS. Select the native mono 48 kHz S16_LE capture device with arecord -l. If these conditions are unavailable, run only the simulator.

## Run from the Station checkout

```sh
python3 -IB verification/test_hil.py
python3 -IB verification/hil.py simulate
# Supply the local by-id symlink, hw:N,M card and expected dial in Hz.
python3 -IB verification/hil.py hardware --cat "$CAT_BY_ID" --card "$CAPTURE" \
    --hz "$EXPECTED_HZ" --ptt-disconnected > bench.json
```

The hardware command requires an explicit physical isolation acknowledgement. Verify the exit code and JSON mode and status. Keep the equipment identity, calibration record, operator, UTC time and git revision with the local record. No raw audio or dial setting goes in the JSON.

After one warm-up, the test times ten pairs of frequency/mode and RX status reads. Only the exact five-byte read requests ending in 03 and E7 are permitted. Each read must succeed within the driver's timeout. Dial and DIG must match throughout. The one-second capture must contain 48,000 samples with RMS from 100 through 20,000 counts, peak below 32,760 and at least 80% of each 20 ms block's energy in the 1 kHz component. These are bench checks, independent of the application's 26 ms fake-controller test. Investigate any refusal or mismatch before repeating. Keep bench timing separate from simulator samples.
