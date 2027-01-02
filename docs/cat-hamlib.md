# CAT through Hamlib: `cat-backend = hamlib`

**Removed (2026-11-29, stage 2 sweep; Physical).** `tools/gale_cat.py` and `tests/test_gale_cat.py`
are removed, and no installer ships `gale_cat.py`: only the station controller writes CAT
(#18 section 2; `docs/station-controller.md`, "Radio drivers"). What follows is the record of what
was built and measured.

**Retired for gale-rx too (2026-11-26).** gale-rx now refuses `cat-backend = hamlib` (exit 2), as
gale-key does. It sets DIG only, and every CAT frame it writes passes cat_guard's 0xBE check,
which cannot see Hamlib's own frames. Hamlib's receive role (`_RX_MODES` in `tools/gale_cat.py`)
sets no DIG either. `HamlibCatPort` is removed from `tools/gale_rx.py`, and `install_rx_sched.sh`
no longer installs `gale_cat.py` (docs/rx-scheduler.md section 2, "Modes"). The rest of this page
records what was built and measured.

**Route (b) test path: a second CAT writer (issue #172).** On this route `ale-scan --source
cat-audio` tunes a receive-only IC-PCR2500 by CAT itself, through `tools/radio_cat.py serve`, while it
decodes the radio's audio. That makes ale-scan a second CAT writer, a departure from "only the station
controller writes CAT" above. Alex chose to test both routes of #172 ("we will test both",
2026-12-07, on the issue); route (a) keeps the one writer, with the PCR as gale-rx's receive-only row.
The departure is limited to that test: the helper drives the radio only through
`tools/radio_drivers.py` (the family's guard and allow-list on every frame, the data file parsed as a
receive-only row's), the PCR family is set-only and allowed on receive-only rows only, and nothing on
the path keys. No other radio or station changes. `src/cat_audio_source.h` and `tools/radio_cat.py`
say the same in their headers.

On this route a visit lasts Td, the switch included: the CAT answer, then Td less the CAT time and the
settle of audio, read to the sample (issue #176). A visit is held past that only by ALE activity.
MIL-STD-188-141B A.5.5.3.2 has a scanning station that detects ALE signaling within its dwell attempt to
achieve word sync. A detection without word sync (the stage-1 tone detector, or a candidate that failed
FEC) holds the visit at most 2 Trw past the detection. The 2 Trw bound is our own reading of what that
attempt needs: the most time a whole word takes to arrive from any phase. Word sync or a decoded word holds
the visit by `--hold-secs`, as on every source; the SDR sources keep `--hold-secs` for any activity.
ale-scan logs one line a minute on this source, with its UTC time: the visits, the visit interval (tune to
tune) p50 and max, the visits held past their listen, and the words.

**Scan squelch** (`--scan-squelch DB|off`, default off). Source: openALE's stage-1 operator
squelch, `third_party/openALE` `Demodulator::set_scan_squelch_enabled` / `set_scan_detect_margin_db`, off in
openALE; ale-scan offers it on cat-audio only, the SDR sources are untouched. How it works:
the stage-1 detector takes an 8-tone Goertzel every 2 ms over 4 ms of audio. A block is tonal when its strongest
tone (plus its neighbour bin) carries at least half of the block's energy, and a block that is not tonal trains a
noise floor (the tracked power of its strongest tone, a fast fall and a slow rise). With the squelch on, a tonal
block counts toward the detector only when its tone power is at least DB above that floor; the detector fires when
three distinct tones each held for three blocks inside 100 ms. The squelch gates this detection, which holds the
visit (rule A above), and nothing else: the word decoder never sees it, and a call that holds the visit through word
sync or a decoded word is held as before. ale-scan builds its decoders fresh each visit, so the floor is learned
from that visit's own non-tonal blocks, not carried across channels as openALE's design has it. DB is 0 to 30;
`off` is openALE's default.

Why the default is off, measured on alpha-01's own audio (issue #172; five minutes off the IC-PCR2500 over the
plan's 15 channels, three of them in the scanner's own pattern at 2 ch/s, replayed through ale-scan's Channel and
AleReceiver). Every hold on that audio was a stage-1 detection on noise: no word sync, no failed-FEC candidate, no
word. The cause was not the noise's level. openALE's `Demodulator` constructor left `last_triple_pos_` unset; only
`reset()` set it, and ale-scan never calls `reset()` on the decoders it builds each visit. A new demodulator read
its per-tone triple times from stale memory (in a scanner, often the last visit's freed demodulator), so tones
counted as recently seen, and one chance triple of one tone met the three-distinct-tones rule. A chance triple
falls in 153 of the 360 visits of that audio; with the times set, 2 of them reach three distinct tones. The
constructor now sets them as `reset()` does. Held visits on that audio, of 360: before the fix 134 with the
squelch off and 56 at 3 dB; after it 1 with the squelch off and 0 at 3 dB.

With the detector fixed, the squelch only costs calls. A real sounding (wave-owl `sound_twas_long`) was mixed into
each channel's own captured noise and one visit landed on it under rule A. When the sounding is already on the
air as the visit starts, word sync mostly holds the visit: 3 dB loses none from -3 dB SNR up (2 of 15 at
-6 dB), 6 dB 3 of 15 at -3 dB. When it starts 200 to 350 ms into the visit, too
late for word sync inside the listen, only the detection holds it. Then, against the squelch off, 3 dB loses 5
to 8 of the 15 channels at -3 and -1 dB SNR in 3 kHz, and 6 dB loses 10 to 13 at -1 to +1 dB. Inference, not
measured: a signal near 0 dB SNR stands only a few dB above the floor in the margin's units, because the floor
tracks the strongest of eight noise bins and the channel's AGC pulls the level down when the signal arrives.

The 3 dB default below, chosen 2026-12-08 on synthetic noise, is superseded the same day by the measurement
above: the noise holds it cut were the unset triple times, and on real audio it loses calls.

How 3 dB was chosen (tests/test_cat_audio.py `Squelch`; real-time harness: a fake arecord at the capture's pace, a
fake CAT helper, 15 channels at 2 ch/s, Td 500 ms). The receiver's own audio could not be had here, so three noise
models: Gaussian noise band-limited 300-2800 Hz and 600-2500 Hz, and white. On the 600-2500 Hz noise the detector
fires on about half of the 484 ms visits, as on alpha-01 (40 of 82 visits a minute held); on 300-2800 Hz on about 3
in 100. The ALE vectors (wave-owl, under `sources/`) were mixed into the noise at +10 to -9 dB SNR in 3 kHz:

| margin | visits held a minute (600-2500 Hz noise) | words decoded at -6 dB SNR (9 runs) |
|---|---|---|
| off | 43 of 75 | 394 |
| 3 dB | 22 of 97 | 383 (no loss at 0 and -3 dB: 513 against 508, 512 against 510) |
| 4 dB | 6 of 113 | 357 |
| 5 dB | 5 of 115 | 266 |

3 dB is the largest margin whose word count is not measurably below the squelch off (the spread between runs at
-6 dB, the edge of decoding, is larger than its 3 % difference). 4 dB and up lose calls at -6 dB. Nothing decodes
at -9 dB with or without it. A strong steady or fading carrier in the passband is far above any noise floor and
the squelch cannot cut its detections; what it cuts is the noise's own peaks. If live holds stay high, the audio
has such carriers.

The audio ending ends the scan (issue #177). On 2026-12-08 arecord failed at once on a busy sound card and
ale-scan went on tuning for 7 hours with nothing to hear. Now arecord exiting, its pipe reaching EOF, or no
audio for 3 s (longer than arecord's whole 2 s buffer) makes ale-scan log one line, `ERROR <UTC>
ale-scan: cat-audio: the audio stopped: <cause>; exiting 1 to be started again`, and exit 1. A tune
that got no audio is never counted as a visit. Alex, 2026-12-08: "it should have failed loudly".

Before that retirement, gale-rx (receive) could drive the radio through Hamlib, loaded in-process
from Ubuntu's `python3-hamlib`, instead of its own FT-897D frames.

**gale-key no longer keys through Hamlib.** Since design v1.9, gale-key is the station's one
keying service (docs/gale-tx.md), and it keys with native CAT only. Its host file refuses
`cat-backend = hamlib`: the service never sends 0xBE, and its guard (`check_frame`, inside
`Cat.send`, the only CAT writer) can check only the frames gale-key itself builds. Hamlib writes
its own bytes, where that guard cannot see them. Section 5 below describes the stage 6a Hamlib
transmit path, which is retired. `hamlib_unkey` and `hamlib_unkey_child` (`gale-key
--hamlib-unkey-child`) are removed from `tools/gale_key.py` as well. Their quiet gap lives on in
the native unkey: `native_unkey_tries` sends 88 three times, then after 0.3 s of quiet once more,
aligned (`tests/test_gale_cat.py` NativeUnkey). The 0xBE guard is `check_frame` in
`tools/cat_guard.py`, which gale-rx imports for its own CAT writes.

There is no daemon and no socket. The tool that opens the radio owns the only Hamlib handle, and
one function calls into it. An earlier design ran a private `rigctld` on loopback. Any local uid
could reach it there, key the radio with the raw `w`/`W` commands, change the cache, toggle the
VFO, or force reopens. That design was dropped.

The code is `tools/gale_cat.py` (gale-key's transmit-mode `HamlibKeyCat`, `hamlib_unkey` and
`hamlib_unkey_child` are removed), and `HamlibCatPort`, formerly in `tools/gale_rx.py`. The tests are
`tests/test_gale_cat.py`, with the byte-recording fake `tests/ft897_fake.py`. The fake runs in
its own process: Hamlib's binding holds Python's GIL while it waits on the port, so a fake thread
in the same process could never answer it.

Labels: **[OM]** FT-897D Operating Manual [1], by printed page; **[HL]** Hamlib 4.5.5 source [2],
by file and line; **measured** (run on munin with Ubuntu's `python3-hamlib` 4.5.5-3.2build2 [3]
against the dummy rig or the pty fake, never a radio); **Inference**. The source lines are the
upstream 4.5.5 tag. The bytes are measured from the packaged library and agree with that source.

## 1. Settings

| Key | Tool | Values | Default |
|---|---|---|---|
| `cat-backend` | gale-rx (`gale-rx.conf`). gale-key's host file accepts `native` only and refuses `hamlib` | `native`, `hamlib` | `native` |
| `hamlib-model` | gale-rx | **`1023` only** | `1023` |
| `cat-port` | gale-rx, unchanged | the SCU-17's `/dev/serial/by-id/...-if00-...` link | none |
| `cat-baud` | gale-rx, unchanged | 4800 | 4800 |

- **Only hamlib checks `hamlib-model`.** With `cat-backend = native` it is not read or validated.
  With `hamlib`, any model other than 1023 is refused (exit 2).
- **A missing binding is refused up front.** If `python3-hamlib` is not installed, both tools
  refuse `hamlib` before they open anything.
- **gale-rx loads `gale_cat` only for `hamlib`.** `scripts/install_rx_sched.sh` installs
  `gale_cat.py` beside `gale_rx.py`.

### Why model 1023, and not 1043

Hamlib lists `1023 Yaesu FT-897` and `1043 Yaesu FT-897D`. **measured:** model 1043 sends
`00 00 00 00 81` while it opens. That is a VFO A/B toggle ([OM] p.65), which changes the radio's
state. Why it happens, in [HL]:
- `rig_open` reads VFO B's frequency (`src/rig.c:1377`).
- Model 1043 has a `set_vfo` (`ft857_set_vfo`, `rigs/yaesu/ft897.c:517-518`), and that function
  toggles with 81 whenever the VFO it reads differs (`rigs/yaesu/ft857.c:633-653`).
- Model 1023 has no `get_vfo` or `set_vfo` (`rigs/yaesu/ft897.c:369-372`), so it never sends 81.

`gale_cat.MODELS` holds 1023 alone. The dummy rig (1) is accepted only in tests.
`test_model_1043_toggles_vfo_at_open` pins the finding.

## 2. How the handle is opened

`gale_cat.HamlibRig` does these steps in order:

1. **Port check.** The caller's `check_cat_port` runs before anything is opened: the by-id name,
   sysfs USB 10c4:ea70 interface 00, and in gale-rx the pinned SCU-17 serial.
2. **The port lock.** `gale_cat` opens the port itself, lowers RTS and DTR at once
   (`TIOCMBIC`), and takes `flock(LOCK_EX|LOCK_NB)` on it. That is the lock pyserial's
   `exclusive=True` takes in native gale-key and native gale-rx. It is held for the handle's whole
   life. Hamlib takes no lock of its own: it opens with `O_RDWR | O_NOCTTY | O_NDELAY` and no flock
   ([HL] `src/serial.c:225`). So a native and a hamlib tool never hold the port together, in
   either order. A held lock means "the CAT port is in use", and nothing is sent.
3. **`set_conf`, then `rig_open`.**

| `set_conf` | Why |
|---|---|
| `serial_speed`, `serial_handshake=None` | the baud given, and no flow control, as native |
| `rts_state=OFF`, `dtr_state=OFF` | Hamlib lowers both lines straight after `open(2)` ([HL] `src/iofunc.c:258-276`), as pyserial does. Left unset, they stay where the kernel raised them |
| `write_delay=0`, `post_write_delay=0` | **each frame goes out in one `write(2)`**. The FT-897 caps set `write_delay=5`, which makes one write per byte with 5 ms between bytes. With that, a process killed mid-frame leaves a partial frame on the line, and that partial shifts every later frame, 88 included. With 0, a kill cannot split a frame (section 5). `post_write_delay` must stay 0: Hamlib reads the acknowledgement only when it is 0 (`ft817_read_ack`, [HL] `rigs/yaesu/ft817.c:1324-1350`) |
| `cache_timeout=0` | Hamlib's frontend cache would answer a get straight after a set with the value just set, and send no byte. **measured** |
| `ptt_type=None` (receive), `RIG` (transmit, unkey) | section 3 |

**The pulses at open (Inference from the kernel code in [docs/m8-dummy-load.md](m8-dummy-load.md)
section 3).** A hamlib open is two `open(2)` calls on the port: the lock's, then Hamlib's. Linux
raises RTS and DTR inside each, so there are two pulses of a few milliseconds, each lowered at
once, before any byte is sent. The native path has one. The FT-897D's CAT/LINEAR jack lists no
RTS input ([OM] p.18). The live check confirms that neither pulse keys.

**Other things measured:** Hamlib starts no thread, which gale-key's one-thread rule needs.
Hamlib's debug output is off: it can print values. Idle and close send nothing. Every result is
checked against `error_status`, and no exception message carries a value.

## 3. Receive mode (gale-rx): why PTT cannot be sent

Each of these stands on its own:

1. **The allow-list at the one call.** `HamlibRig._call` is the only code in the tools that calls
   into Hamlib after open. Each argument is checked by type and value. In receive mode the list
   is:
   - `set_freq(VFO_CURR, int Hz)`. The frequency must be on a 10 Hz step, and the FT-897D's packed
     BCD of it must hold no byte 08 (PTT ON's opcode). `gale_cat` checks this itself, so a
     future receive caller is covered without gale-rx's `check_frame`
   - `set_mode(USB|LSB|CW|AM)`
   - `get_freq()` and `get_mode()`
   - `get_level_i(RAWSTR)` and `get_dcd()`. These two give the S-meter and the squelch, both from
     E7 on the FT-897D ([HL] `rigs/yaesu/ft897.c:928-947`, `:1013-1037`).

   There is no `set_ptt`. There is also no `vfo_op`, split, RIT/XIT, `set_level`, `set_func`,
   `set_conf`, `set_powerstat`, `send_morse`, memory call, or anything else. The tables are
   read-only mappings.

   **This is a coding rule inside the process, not a barrier.** The handle is held in closures,
   so no attribute names it and it is not reached by accident. But code in the same process can
   still reach it deliberately, through the closure's cells (the tests do, on purpose). The
   binding then exposes every Hamlib call, `set_conf` and `set_func` among them. The layers
   that hold whatever Python code does are layer 3 (`ptt_type=None`, inside Hamlib) and the
   radio's own behaviour.
2. **gale-rx's frame rules come first.** `HamlibCatPort` runs `check_frame` on the FT-897D frame
   for every frequency and mode. That keeps byte 08 out of every position, refuses FM, DIG and
   PKT, and checks the range.
3. **Hamlib's own refusal.** With `ptt_type=None`, `rig_set_ptt` returns `-RIG_EINVAL` from its
   default case before the backend is reached ([HL] `src/rig.c:3277-3279`).
4. **The port checks and the lock** (section 2).

**Proof** (`tests/test_gale_cat.py`):
- **Dummy rig:** in receive mode, `set_ptt` with ON, ON_MIC or ON_DATA, called on the raw handle
  past the allow-list, **fails with -RIG_EINVAL**. In transmit mode the same ON call succeeds and
  `get_ptt` reads ON. So `ptt_type` is what refuses it (`DummyRig`).
- **FT-897 backend on the pty fake:** those calls and OFF all fail, and they put **zero bytes**
  on the line. Through `gale_cat`, `set_ptt` raises `Refused` before Hamlib is called.
- **Fuzzing:** every receive method was called with fuzzed arguments against a recording
  stand-in for the handle. Only receive-list calls reached it (`AllowList`).
- **A gale-rx run** (park, then net) put no byte 08 on the line in any position. Its opcodes are a
  subset of {01, 07, 03, E7, F7, BB} (`GaleRxHamlib.test_run_park_then_net`).

## 4. The bytes, Hamlib against native (FT-897D, model 1023, in-process)

**measured**, every byte received by `tests/ft897_fake.py`, and checked by `FT897Bytes`,
`GaleKeyHamlib` and `GaleRxHamlib`. The frequency is [OM] p.65's example, 14.23456 MHz.

| Step | Native | Hamlib (model 1023) |
|---|---|---|
| open | nothing | `00 00 00 00 03` `00 78 00 00 BB` `00 00 00 00 F7` `00 8C 00 00 BB`, then `00 00 00 00 03` `00 78 00 00 BB` when the backend's 50 ms cache has expired ([HL] `src/rig.c:1371-1392`) |
| set mode USB / DIG | `01 00 00 00 07` / `0A 00 00 00 07` | the same (`USB` / `PKTUSB`), ack read |
| set frequency | `01 42 34 56 01`, ack read | `01 42 34 56 01`, ack read, then `03` + `BB 0078` (Hamlib reads it back) |
| get frequency | `00 00 00 00 03` | `03` + `BB 0078` |
| get mode | the same 03 reply | `03` + `BB 0078`, or nothing when the frequency's reply is under 50 ms old |
| status (gale-rx) | `00 00 00 00 E7` | `E7`, once for both reads when under 50 ms apart |
| PTT on / off (transmit) | `08` / `88`, no ack read | `08` / `88`, ack read (up to Hamlib's 200 ms timeout), then 50 ms after off ([HL] `src/rig.c:3289`) |

**The order.** gale-key and gale-rx set the frequency, then the mode, then the frequency again,
then read both back, on both backends. On the FT-897D a band change can load the band's stored
mode, and a mode change between DIG and USB can move the dial ([m8-dummy-load.md](m8-dummy-load.md)
section 2), so either order alone can read back wrong.

**The backend's 50 ms cache** (`FT897_CACHE_TIMEOUT`, [HL] `rigs/yaesu/ft897.h:68`) is cleared by
every set: `ft897_set_freq` and `ft897_set_mode` call `rig_force_cache_timeout`. So a get after a
set always reads the radio (`test_set_clears_the_backend_cache`). Two gets within 50 ms share one
reply, which is a real reading. With the frequency set last, the get frequency and get mode that
follow may be answered from the `03` Hamlib sends straight after `set_freq`. That reply was read
after all three sets (`GaleKeyHamlib.test_keys_and_unkeys_through_hamlib`). Hamlib's frontend cache is
off (`cache_timeout=0`), so a `set_freq` to the frequency it last read is still sent
(`test_restart_with_the_radio_left_in_dig`).

### Every byte Hamlib sends on open or for status that native never sent

| Frame | What it is | Could it key the radio? |
|---|---|---|
| `00 78 00 00 BB` | EEPROM read of address 0078, after every 03, for the DIG submode bits ([HL] `rigs/yaesu/ft897.c:621-647`, `:707-714`) | **opcode BB is not in [OM] p.65's opcode chart: NOT DETERMINABLE from the manual.** Hamlib sends it as a read and takes 2 bytes back. No byte is 08. Inference: it does not key. The live check confirms |
| `00 8C 00 00 BB` | EEPROM read of 008D, masked to 008C, for the split state ([HL] `rigs/yaesu/ft897.c:1257-1287`). Sent at open, when F7 says the radio is receiving | the same as the line above |
| `00 00 00 00 F7` | Read TX Status at open, [OM] p.65 Note 4. Hamlib reads PTT from bit 7, PTT on when 0 ([HL] `rigs/yaesu/ft897.c:829-845`) | a documented read. No byte 08. Inference: no |
| `00 00 00 00 03` at open | Read Frequency & Mode, before anything is set | a documented read. Native gale-rx sends it at first start too |

In receive mode, Hamlib adds BB and F7 to the native {01, 07, 03, E7} and nothing else
(`test_receive_bytes_exactly`). In transmit mode, byte 08 appears only as the PTT ON opcode
(`test_keys_and_unkeys_through_hamlib`).

## 5. Transmit mode (gale-key): RETIRED

**Retired with design v1.9.** The gale-key service refuses `cat-backend = hamlib`, because its 0xBE
guard sees only gale-key's own frames, not Hamlib's (the top of this page). What follows is the
stage 6a Hamlib transmit path as it was built and tested. It is kept as a record. None of it is
in the code now: the unkey steps (`hamlib_unkey`) went with design v1.9's review, and only their
native gap remains, in `native_unkey_tries`.

Everything in [docs/m8-dummy-load.md](m8-dummy-load.md) stands: the interlock, the port checks, the
channel list, the -6 dBFS level cap, the signal handling and the one
thread. With `cat-backend = hamlib`:

- **Transmit allow-list.** It adds `set_ptt(VFO_CURR, RIG_PTT_ON or RIG_PTT_OFF)`. It refuses
  `RIG_PTT_ON_MIC` and `RIG_PTT_ON_DATA`, because Hamlib turns them into PTT ON ([HL]
  `src/rig.c:3029-3032`; **measured** earlier through rigctl: `T 2` sent `00 00 00 00 08`).
- **Mode DIG.** It is set as `PKTUSB`, which sends `0A 00 00 00 07`, the same as native. The
  readback accepts `PKTUSB`, `PKTLSB`, `RTTY` or `RTTYR`, because Hamlib names DIG by the radio's
  DIG submode ([HL] `rigs/yaesu/ft897.c:791-805`).
- **A Hamlib call cannot be bounded from inside gale-key.** `set_ptt` waits up to 200 ms for the
  acknowledgement, and a write that blocks in the kernel blocks the process. So before it calls
  `set_ptt(OFF)`, gale-key writes "unkeying" to the watchdog's pipe. The watchdog then starts a
  `HAMLIB_STALL_S` = 1.5 s timer. If "unkeyed" has not come by then, it runs its unkey steps at
  once, without waiting for the playback deadline. If PTT off fails, gale-key exits 5 and the
  watchdog unkeys when the pipe closes. `test_stalled_ptt_off_watchdog_unkeys` uses a test hook
  in which `set_ptt(OFF)` never returns: the watchdog unkeys about 1.5 s later, while gale-key
  is still stuck.

### The watchdog: Hamlib is never trusted alone

The watchdog is the same separate process, fed by the same pipe. In hamlib mode it loads
`gale_cat` and the binding before it reports ready; if it cannot, gale-key never keys. When it
must unkey, `hamlib_unkey` runs these steps against a hard deadline of `HAMLIB_UNKEY_S` = 3 s
from its start:

0. **Start the Hamlib unkey process** (`gale-key --hamlib-unkey-child`). It loads Hamlib while
   steps 1-2 run, reports ready, and waits.
1. **Native 88, after 300 ms of quiet.** For FT-897 models, after `HAMLIB_GAP_S` = 300 ms of
   quiet, the watchdog sends 88 three times through pyserial, without the lock, as the native
   watchdog does. Each write and drain is bounded to `HAMLIB_NATIVE_SEND_S` = 0.2 s. The gap is
   there for a partial frame: if the radio drops a partial frame after
   a gap, the 88s that follow line up. The manual allows up to 200 ms between the bytes of a frame
   ([OM] p.64). That the radio drops a partial frame after a longer gap is an inference, and the
   live check confirms it.
2. **Hamlib PTT OFF, not trusted.** The Hamlib process is told to go. It opens the port without
   the lock, in the unkey role, whose allow-list holds `set_ptt(OFF)` and nothing else. It sends
   PTT OFF three times. It must be done by `child_end`, which leaves room for step 3. If it is
   not, it is killed, and the watchdog waits for its exit, at most `HAMLIB_KILL_WAIT_S` =
   0.3 s, so nothing it started writes during the quiet gap that follows. A process stuck in the
   kernel that is not gone by then is logged ("not gone after 0.3 s") and left; that is the one
   case in which it could still write during the gap. Its result is logged and **never counted
   as confirmation**.
3. **Native 88 again.** After 300 ms more, 88 three times again.

`ok` means some native 88 went out. The steps are logged in `watchdog-unkey-done`.

**The worst case, by arithmetic.** Each native round is at most 3 × (0.2 s + 0.05 s) = 0.75 s,
plus the port's open. `child_end` = start + 3 s − (0.3 s kill wait + 0.3 s gap + 0.75 s) =
start + 1.65 s. The first round ends by about start + 1.05 s at worst, which leaves the Hamlib
process about 0.6 s; when it is out of time it is killed, and the native rounds still go. Step 3
starts by start + 2.25 s and ends by start + 3.0 s. The true worst case is 3.0 s, plus the two
port opens and process scheduling. `test_a_stuck_hamlib_cannot_stop_the_native_88` asserts the
whole unkey under 3.5 s with a Hamlib process that never returns.

**What the tests show:**
- **No split frames.** With `write_delay=0`, 25 random SIGKILLs of a Hamlib writer never left a
  partial frame. With the caps' 5 ms, a kill did leave one (`SplitFrames`).
- **The gap works, with a modelled radio.** After a partial frame, the 300 ms gap makes the fake
  drop it, and all nine 88s read as 88. Without the gap, 88 is misread and PTT stays on.
- **Bounded.** A Hamlib process that never returns is killed and waited for, and both native
  rounds still go, inside the bound.
- **Stalled PTT off:** the watchdog unkeys about 1.5 s after "unkeying", while gale-key is still
  stuck in `set_ptt(OFF)`.
- **gale-key SIGKILLed mid-burst:** native 88, Hamlib, native 88.
- **gale-key SIGSTOPped** while it holds the handle and the lock: the watchdog unkeys at its
  deadline, past the lock.
- **The lock, both orders** (`Lock`): native holds it and Hamlib is refused with nothing sent;
  Hamlib holds it and native is refused; the unkey paths still open without it.

In stage 6a, `gale-key --unkey` with `cat-backend = hamlib` ran the same steps. It now asks the
service, and with no service answering it sends native 88 only. A pulled USB cable defeats every
path; the radio's time-out timer (menu 084) is the last backstop, as before.

## 6. Residual risks

- **Another program with the same user's rights** can still open the tty itself, as with
  native. There is no other door: no daemon and no socket.
- **The unkey paths take no lock,** so they can share the port with a stuck keying run. The gap
  and the whole-frame writes keep their frames aligned.
- **Two RTS/DTR pulses at a hamlib open** (section 2).
- **Hamlib reopens nothing by itself** in this design: the tools close the handle on any error.

## 7. How to add a radio

`gale_cat.MODELS` is pinned to 1023. **Adding a radio is a code change, reviewed like this one:**

1. Find its Hamlib model with `rigctl -l`. Read its caps with `rigctl -m N -u -r /dev/null`. Never
   run rigctl without `-r`: the default port is `/dev/rig`.
2. **Audit its open and status bytes before it goes near a radio.** Run it against a pty fake of
   its protocol, as `FT897Bytes` does. List every byte it sends that its manual does not document
   as a read. Look in particular for VFO, split and band changes at open, as 1043's 81.
3. Check its caps' `write_delay`. Keep `write_delay=0`, or prove that its frames survive a kill.
4. Add the model to `MODELS` and to `HAMLIB_MODELS` in gale-key. Then change what is still
   FT-897D-specific:
   - `check_cat_port` (the SCU-17's CP2105 only);
   - gale-rx's `check_frame`, which is stricter than needed for another protocol but not unsafe;
   - `HAMLIB_MODE_BYTES`, `HAMLIB_MODES` and `HAMLIB_READBACK`;
   - gale-key's `BAUDS` and the interlock's radio name;
   - the watchdog's native 88. It exists only for the FT-897 family, so for any other radio the
     unkey would rest on Hamlib alone, which this design does not accept.
5. Run the live check in section 8 for that radio.

## 8. The live check on the FT-897D (before `hamlib` becomes a default)

On the dummy load, with the 6a procedure ([docs/m8-dummy-load.md](m8-dummy-load.md) section 7)
and gale-rx's unit stopped by Alex:

1. **BB is a read.** After a hamlib open, the frequency, mode, VFO, split and menus are
   unchanged. The radio answers BB with 2 bytes, so Hamlib reports no timeout.
2. **F7 keys nothing.** The TX indicator stays off through the open.
3. **The two pulses at open key nothing,** the same check as step 8 of the 6a procedure.
4. **The acknowledgements after 08 and 88** arrive as Hamlib expects, and PTT off is prompt.
   (Steps 4, 5, 8 and 9 were for the retired gale-key transmit path, section 5. They apply only
   if Hamlib keying is ever brought back, which the 0xBE guard rules out as built.)
5. **The radio drops a partial frame after 300 ms of quiet.** Send three bytes of a frame, wait
   300 ms, then 88: the radio must unkey. Steps 1 and 3 of the watchdog rest on this.
6. **Readback.** Frequency and mode read back correctly. DIG reads as `PKTUSB`, `PKTLSB`, `RTTY`
   or `RTTYR`, as menu DIG MODE is set.
7. **Receive mode:** gale-rx with `hamlib` leaves the radio on receive through a full schedule
   slot.
8. **The watchdog:** SIGKILL gale-key mid-burst. The radio unkeys at the first native 88, about
   0.3 s after the kill. The whole unkey finishes inside about 3 s.
9. **The lock:** with the gale-rx unit running (native), a hamlib gale-key run is refused with
   "in use" and sends nothing.

## References

[1] Yaesu Musen Co., Ltd., *FT-897D Operating Manual*, EH012M105. Cited by the printed page
number in each page's footer. [Online]. Available: https://www.yaesu.com/Files/4CB893D7-1018-01AF-FA97E9E9AD48B50C/FT-897D_OM_ENG_EH012M105.pdf

[2] Hamlib project, *Hamlib*, tag 4.5.5: `src/rig.c`, `src/iofunc.c`, `src/serial.c`,
`rigs/yaesu/ft897.c`, `rigs/yaesu/ft897.h`, `rigs/yaesu/ft857.c`, `rigs/yaesu/ft817.c`.
LGPL-2.1-or-later. https://github.com/Hamlib/Hamlib/tree/4.5.5

[3] Ubuntu, `python3-hamlib` 4.5.5-3.2build2 (noble), the Python binding measured.
https://packages.ubuntu.com/noble/python3-hamlib
