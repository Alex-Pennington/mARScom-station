# gale-rx: receive scheduler and recorder on munin

gale-rx keeps munin's Yaesu FT-897D, driven through the SCU-17, on the scheduled net. Between
nets it parks the radio. It records the radio's audio continuously and decodes every closed
recording.

gale-rx is also the station controller (`docs/station-controller.md`). It takes each send from
the core, builds the burst and orders its key from gale-key. It does not key the radio itself:
it holds no PTT line, and its CAT port cannot send PTT (section 2). The radio is on a live
antenna, so every key goes through gale-key's gates and nowhere else.

**gale-rx now runs on Gangleri** (2026-11-26), where the FT-897D and its SCU-17 moved. Its munin
unit is stopped and disabled, and nothing of gale-rx runs on munin. Section 5a covers Gangleri:
the devices by fixed name, the root steps, the safety checks before a start and the CPU budget
beside the scanner. "munin" below is where a measurement was made or where the radio stood.

Labels: **[OM]** FT-897D Operating Manual [1], **[SCU]** SCU-17 Instruction Manual [2],
**[DRV]** Yaesu Virtual COM Port Driver Installation Manual [3], **[src]** source code in this
repo, **measured** (on munin), **Inference**. [OM] page numbers are the printed ones, read from
each page's footer, with the PDF page beside them (printed page N is PDF page N+2): the CAT Data
Protocol is on printed p.64 (PDF 66), the Opcode Command Chart on p.65 (PDF 67) and the
specifications on p.2 (PDF 4), as `docs/m8-dummy-load.md` cites them. Its port facts (section 3)
are the ones used here.

The files are:

- the tool, `tools/gale_rx.py`;
- the FLAC writer, `tools/gale_flac.py`;
- the tests, `tests/test_gale_rx.py`;
- the build, install and unit script, `scripts/install_rx_sched.sh`.
- section 8 describes the archive to uror, `tools/archive_to_uror.py`, retired on 2026-11-29.

## 1. What it does

| Part | What happens |
|---|---|
| Schedule | A private copy of Gangleri's `local/net_schedule.txt` and `local/net_plans/*.plan`. Each line is `DAY HHMM(Zulu) PLAN MODE  # PRIMARY/TRAFFIC + NETS` (`tools/checkerboard.py`). A slot runs until the next one, round the week. The copy is taken by `scp`, read only, files whole, at start, every `schedule-refresh-h` hours (default 6) and on SIGHUP. A new copy that does not load never replaces the current one. |
| Reloads | After every copy (at start, every 6 h, on SIGHUP), gale-rx re-reads the schedule, `slot-channels.txt` and `park.txt`. It also re-reads them within a minute of any of them changing. A file that does not parse is refused whole (section 2, "Private files"). |
| Net or park | A slot is a **net slot** when its plan holds channels (`record` or `voice` lines). Any other slot **parks**. |
| Channel rule | The radio has one receiver, and a plan holds several channels. gale-rx takes the first of these that applies. (1) `slot-channels.txt` names the slot: `DAY HHMM INDEX [MODE]` or `DAY HHMM park`. (2) Otherwise it takes the plan channel labelled with the first net designator after `+` in the slot's comment. (3) Otherwise it takes the plan's first channel. INDEX counts the plan's channels from 0, in file order. MODE defaults to USB. |
| Park | At first start, before anything is set, gale-rx reads the radio once with CAT 03. That is the frequency Alex left it on. It keeps the result in `park.txt`, with the mode it was read in, which is recorded and not restored: the park is set in DIG, as every tune is (the Modes row). The park is tuned only as a channel of the channel table, in its own service (`docs/station-controller.md`, "No back door"); a park dial that names none is not tuned, and the radio is left where it is. `park.override` is retired: it is never read, and one left on disk is logged once (`park-override-ignored`). Until park is known, gale-rx sends no set command at all. |
| Recording | arecord captures 48 kHz S16_LE from `hw:CARD=CODEC,DEV=0`, **mono by default** (`channels = 2` gives stereo). gale-rx writes it as lossless FLAC. A new file starts at each slot boundary and at each UTC hour. There is no hour split when the slot ends within 5 minutes after the hour. **Tuning follows the schedule even while recording is paused.** |
| Names | `rec/YYYY-MM-DD/YYYYMMDDTHHMMSSZ_net-DAYHHMMZ.flac` or `..._park.flac`, plus a sidecar `.json` with the same stem. **A name never carries a frequency.** The sidecar names the channel as `plan` + `channel_index` (into the private plan). It also holds `channel_rule`, `mode`, the tune result (`set`, `readback_ok`), `rx_status` (about every 60 s: the E7 S-meter, and `squelch_open` from bit 7, which is 0 when the squelch is off and a signal is present [OM] p.65 (PDF 67) Note 3), and `overrun_count` with the time of each overrun. |
| Decoding | Each closed recording is decoded by one decoder process at a time, at nice 19, I/O class idle (section 4). |

**Measured on munin.** The two CODEC channels carry the same signal: correlation 1.0000, gain
within 0.4 %. They are not bit-identical: up to about 100 LSB of independent ADC difference over
three recordings. That difference is ADC noise and buys the decoders nothing, so mono is the
default (the coordinator's decision). Stereo stays a setting. A 600 s CODEC recording encodes to FLAC at
**5.0 GB per day in stereo** and **2.8 GB per day in mono**. Both decode back sample for sample.
munin has libsndfile and libFLAC but no `flac` program. `tools/gale_flac.py` calls libsndfile
through ctypes, so no package is installed.

**Storage.** gale-rx records into its buffer on this host, decodes there, and its mover lands
each decoded recording on the data store (section 7a). It deletes a recording only from its
buffer, and only once a verified copy is on the store. The archive to uror carries no FT-897D
audio (section 8). gale-rx checks the buffer's free space every minute (`disk-check-s`).

- Below `min-free-gb` (default 10), recording stops and gale-rx logs
  `DISK-LOW-RECORDING-PAUSED`. It repeats the line every 15 minutes and resumes on its own when
  space returns.
- A write that fails (a full disk, an I/O error) does the same and logs
  `RECORDER-WRITE-ERROR-PAUSED` with the errno name. It never crashes the recorder.

Retention on munin follows the archive: a recording stays until it is closed, decoded and
copied to uror.

## 2. Why it cannot transmit

| Guard | How |
|---|---|
| Separate tool | `gale_rx.py` never imports `gale_key`, the stage 6a keying tool, and has no PTT code. A test parses the source and checks that. |
| One write, behind an allow-list | `CatPort._write_frame` is the only code that writes to the port. A test finds exactly one port write in the source, inside it. Before writing, it calls `check_frame`, which accepts a 5-byte frame only when **all** of these hold. The opcode is 01 (set frequency), 07 (set mode), 03 (read frequency and mode) or E7 (read RX status) [OM] p.65 (PDF 67). The parameters are exactly what that opcode takes: packed BCD inside HF (1.8 to 29.99999 MHz, as gale-key) for 01; DIG and three zero bytes for 07; four zero bytes for 03 and E7. **No byte in any position is 08.** |
| Why 08 is banned in every position | The opcode is the 5th byte [OM] p.64 (PDF 66). If the radio and gale-rx ever lose frame alignment (a byte lost or gained, for example at port open), a parameter byte becomes the opcode. Banning the byte makes PTT ON (08 [OM] p.65 (PDF 67)) unreachable even then. **FM mode** (Set Mode P1 = 08) cannot be set as a result. Neither can **any frequency whose packed BCD holds a 08 byte**. The BCD is eight digits of 10 Hz, packed two per byte [OM] p.65 (PDF 67), so a byte reads 08 when one of these digit pairs is 0 then 8: |
| | - 100 MHz and 10 MHz: **80 to 89.99999 MHz**; |
| | - 1 MHz and 100 kHz: **x0.8 to x0.89999 MHz** (0.8, 10.8, 20.8 ... MHz, the first 100 kHz of each); |
| | - 10 kHz and 1 kHz: **any frequency whose kHz part reads x08** (a 1 kHz span in every 100 kHz); |
| | - 100 Hz and 10 Hz: **any frequency ending in 080 to 089 Hz**. |
| Modes | **gale-rx sets one mode, DIG** (Set Mode P1 0A [OM] p.65 (PDF 67)), on every tune, park included. **Never USB or LSB**: gale-key keys only in DIG (design v1.9) and refuses a radio it finds in SSB, so a receive must not leave the radio there. DIG takes the DATA jack [OM] p.38 (PDF 40), where the SCU-17's audio is. The mode byte, `radio_mode.MODES["DIG"]`, is gale-key's, from `tools/radio_mode.py`, which both import. **All digital traffic is upper sideband** (Alex, 2026-11-26, #18): the radio's DIG MODE menu (USER-U) is the operator's panel setting, and no program writes or reads it. **A net channel is tuned only when the channel table** (the table of record in `channels-dir`, the only channel list read when that directory is there (docs/station-controller.md, "The channel table"); with no such directory gale-rx still reads the core's plan through `radio_mode.read_channel_table` and logs `CHANNEL-TABLE-FROM-CORE-PLAN`, a stage 1 fallback kept for one release) **holds it as a USB channel of a service that has a table** (`tools/services.py`), by the plan label gale-rx uses as its designator. Otherwise the slot parks, with one `CHANNEL-REFUSED` line per slot (`why_code` `no-channel`, `plan-mismatch`, `no-table` or `not-usb`; never the channel's name or frequency). A row's service is the plan's eighth field; a row with none, or one no table defines, belongs to no service and is never tuned. FM is out because of the 08 byte. `slot-channels.txt` refuses any mode but DIG. **What this gives up:** gale-rx used to refuse DIG as a precaution, because VOX could key the radio from audio on the DATA jack, and the manual's DIG pages do not say whether VOX acts there. In DIG that guard is gone. What stands instead: the CODEC is root:scu17-audio 0660, out of the seat's reach (section 5a); gale-rx opens it for capture only; gale-key never uses VOX. **VOX must be off at the radio**: a bench check in section 3. |
| Baud | **4800 only**, menu 019's default [OM] p.54 (PDF 56), p.57 (PDF 59). If the host sends faster than the radio's rate, the radio's UART misreads the bytes, and a misread byte can be 08. Any other `cat-baud` is refused. The safety check (section 3) confirms menu 019 = 4800 on the front panel. |
| Resync | The protocol allows "up to 200 ms between each byte" [OM] p.64 (PDF 66). **The manual does not say the radio drops a partial block after a gap.** gale-rx idles at least 300 ms before the first block after open and after any error or timeout. That realigns frames only if the radio does drop a partial block, and the 08 ban does not depend on it. |
| Tune order | A tune sets the frequency (01), then the mode (07), then the frequency (01) again, then reads both back (03). The FT-897D changes one setting when the other is set ([docs/m8-dummy-load.md](m8-dummy-load.md) section 2). A set frequency onto another band loads that band's stored mode (inference, from 6a run 4), so the mode goes after the frequency: a band left in DIG by a 6a run would otherwise read back DIG. A mode change between DIG and USB moves the dial when menu 038 is not USER-U (on munin, 2026-11-23: from DIG, set mode USB read back 2120 Hz high; from USB, set mode DIG 2120 Hz low), so the frequency is set again after the mode. Either order alone can end in CAT-DESYNC. `test_restart_with_the_radio_left_in_ssb`, `test_band_change_onto_a_band_that_holds_ssb` and `test_band_change_and_dial_move` run it against a fake radio that moves its dial and keeps a band stack that way, now into DIG. When the target band's stack holds USB or LSB, the radio sits in that SSB mode for up to about 0.3 s, between the first set frequency and the set DIG (the wait for the first acknowledgement); gale-rx keys nothing. A CAT-DESYNC can leave it there, and gale-key then refuses to key (its pre-key check requires DIG). Not tested, and fail-safe: if a dial move crosses a band edge, the second set frequency is itself a band change and loads that band's stored mode; the read-back then differs and CAT stops (CAT-DESYNC), and gale-key refuses to key. |
| CAT-DESYNC | Any read-back that differs from what was set, or two tune failures in a row, logs `CAT-DESYNC-CAT-STOPPED-UNTIL-RESTART`. gale-rx then sends no CAT at all until it is restarted. **Recording goes on.** The `tune` log line says which field differed (`freq_ok`, `mode_ok`), whether bit 7 of the mode byte was set, and how many acknowledgement bytes have come since open. It never gives a value. |
| Acknowledgements | The radio answers each set command (01, 07) with one byte. **The manual does not say so.** Hamlib's FT-897 backend reads one byte after every command it sends [4]. On munin's first live start, the park read (the first command after open) succeeded, and the read-back right after the first 01 and 07 did not match, so CAT-DESYNC stopped CAT as designed. **Inference**, since that log did not yet record which field differed: an acknowledgement that arrived after gale-rx flushed its input sat ahead of the 03 reply and shifted it by a byte. A second explanation fits as well, if the radio was in DIG at that start, which is not known: gale-rx then set the frequency before the mode, and the FT-897D moves its dial 2120 Hz on a change from DIG to USB (the "Tune order" row above), so the frequency would have read back wrong. The fake radio in the tests reproduces that shape. gale-rx now waits up to 0.3 s for that byte after each set (none arriving is not an error). After every reply it checks that no further byte follows within 50 ms; one that does means the reply was shifted, which is an error, never a value. This is the radio-to-host direction: nothing extra reaches the radio's input. |
| Mode byte | The read mode byte is compared and named by its low 7 bits, as Hamlib does (`fm_status[4] & 0x7f`) [4]. The manual's Note 5 [OM] p.65 (PDF 67) lists the modes without a flag bit. |
| Port access | On Gangleri the SCU-17's ports come from gale-key's rule, `tools/udev/99-greybeard-scu17-ports.rules`, matched by the CP2105's serial (`ID_SERIAL_SHORT`, the station's own, written nowhere in this repo): `/dev/scu17-cat` on interface 00 (Enhanced, CAT), with an ACL for the station user, and `/dev/scu17-ptt` on interface 01 (Standard, PTT), root:gale-ptt 0660. gale-rx runs as mint, who is in `dialout` (read on Gangleri 2026-11-26) but must never be in `gale-ptt`. So nothing running as mint can open interface 01: a hardware-level guarantee to keep. **`gale_rx.py preflight` checks it before every start** (section 5a) and refuses when this user can open any SCU-17 interface-01 tty or `/dev/scu17-ptt`. munin's old CAT rule (an ACL for rayven on interface 00) is retired. The rules take effect at the next plug-in (never `udevadm trigger` with the radio connected). |
| A slot that cannot be set | The slot parks. The radio never stays on the previous slot's channel. **Measured on the current copy:** 0 of 46 net slots are affected. |
| A park that cannot be set | That happens when the park frequency holds a 08 byte. gale-rx then **never tunes at all**, and every slot is recorded where the radio sits. Leaving a park that cannot be restored would strand the radio on a net channel. A park read in another mode (FM, PKT, ...) is no longer such a case: its frequency is set in DIG. `gale-rx check` reports `park_settable` after the first start. |
| Ports | gale-rx opens only `/dev/scu17-cat`, the udev rule's name for interface 00 (`tools/udev/99-greybeard-scu17*.rules`, by the CP2105's `ID_SERIAL_SHORT`), or a `/dev/serial/by-id/` link that names `-if00-`, with the **SCU-17's serial number, pinned** as `scu17-serial` in the private conf. The link must resolve to a `ttyUSB`, and sysfs must show USB 10c4:ea70, interface 00, and the same serial number. Interface 00 is the Enhanced COM Port used for CAT [DRV] p.5. Interface 01, the Standard COM Port (PTT on RTS as shipped [SCU] p.15, p.31), is refused by name (`scu17-ptt`, any other `scu17` name, `-if01-`) and by sysfs, and is never opened. `/dev/scu17-cat` gets the same checks as a by-id link: it must be a symlink to a `ttyUSB` whose sysfs shows 10c4:ea70, interface 00 and the pinned serial. Without `scu17-serial`, gale-rx refuses to run. RTS and DTR are set False before `open()`. 8N2 [OM] p.64 (PDF 66). HUPCL stays set. The port is held open and exclusive while gale-rx runs. A raw `/dev/ttyUSB*` path is refused. |
| Private files | `park.txt` and `slot-channels.txt` are parsed strictly. An error names the file, the line and the field, **never the value**. While a park file is refused, gale-rx neither reads nor sets anything by CAT. A refused `slot-channels.txt` keeps the previous schedule; with none loaded yet, the radio parks. An unexpected crash is logged as `CRASH` with the exception type and line number only. |
| Crash loop | The unit stops after 5 starts in 10 minutes (`StartLimitIntervalSec=600`, `StartLimitBurst=5`). Otherwise it would reopen the port, with its RTS/DTR pulse, every 30 s for ever. |
| Audio | The CODEC is opened only by `arecord`, for capture. No player is run, and a recorder named `aplay` is refused. |
| Tests | `tests/test_gale_rx.py` covers these routes. Every opcode other than the four is refused, and 08 is refused in each of the five positions. Each CatPort method was tried with 08-bearing input. A fuzz test sends 20 000 random frequencies, modes and raw frames: no 08 byte reaches the port, and every frame's opcode is in the list. The CLI has no raw-send route. A full run against a fake radio puts no 08 on the wire. Other tests cover: the baud, serial and mode refusals; the 300 ms idle; CAT-DESYNC on a wrong read-back and on two failures; park-file errors that never carry the value; and the write-error pause. |

What the guards do not cover:

- **The kernel's RTS/DTR pulse at `open(2)`.** It is the same pulse as in `docs/m8-dummy-load.md`
  section 3. On interface 00 it reaches only the CAT cable's RTS pin. The FT-897D's CAT/LINEAR
  jack lists no RTS input [OM] p.18 (PDF 20). Inference: it keys nothing. The first-open check (section 3)
  watches for it.
- **Another program.** Something else could open interface 01. The udev rule and the masked
  ModemManager from `docs/m8-dummy-load.md` section 3 are the guard there.

## 3. First open: the safety check (Alex present)

On Gangleri, `gale_rx.py preflight` (section 5a) comes first and must pass. In steps 0 and 2
below, read mint for rayven, and step 0 is the preflight's `ptt` line.

The first `start` is the first time anything opens the real CAT port with the radio on an antenna.
It needs Alex at the radio. The coordinator arranges it.

0. `getfacl /dev/serial/by-id/*-if00-port0` lists `user:rayven:rw-`, and `getfacl` on the if01 link
   does not list rayven.
1. On the radio's front panel, confirm **menu 019 CAT RATE = 4800** [OM] p.54 (PDF 56), p.57 (PDF 59), and menu
   020 CAT/LIN/TUN = CAT. gale-rx runs 4800 only.
   - **VOX off** (the VOX key). In DIG the DATA jack is the transmit audio input, and nothing in
     gale-rx can see VOX (the Modes row in section 2).
   - **DIG MODE (menu 038) is USER-U**: all digital traffic is upper sideband. It is the operator's
     panel setting; CAT can neither set nor read it.
2. On munin, `scu17-serial` must be set in the private `gale-rx.conf` (the by-id name carries the
   serial). Run `python3 -I ~/.local/lib/greybeard-ale/rx-sched/gale_rx.py check`. It opens
   nothing. It must show `cat_port` "SCU-17 interface 00, serial pinned (sysfs identity ok)" and
   `audio` `hw:CARD=CODEC,DEV=0`. The schedule must be loaded and `net_slots_parked_08` counted.
3. Check that no other program holds the CODEC: `fuser -v /dev/snd/*` lists no arecord. An earlier
   recorder holding it makes gale-rx's arecord fail with "busy" and retry every 60 s at most.
4. Alex at the radio, watching the **SCU-17 TX LED** (it "illuminates during transmission" [SCU]
   p.4) and the radio's TX indicator. Run `systemctl --user start gale-rx`.
5. **Neither TX indicator may light**: not at port open, not at the 03 read, not at the first
   tune. If one does, run `systemctl --user stop gale-rx` and switch the radio off.
6. The first CAT command on the wire is 03, which reads the park. Then the radio moves to the
   current slot's channel, or stays parked. In the private log (`gale-rx.log`) check for
   `park-read ok`, then `tune ok=True`. Check also that there is **no** `CAT-DESYNC` line. The
   radio's display shows DIG.
7. **Receive audio reaches the CODEC in DIG. NOT CHECKED: it cannot be checked with the radio
   unpowered.** DIG routes the receiver to the DATA jack [OM] p.38 (PDF 40), which is what the
   SCU-17 carries (**inference** from the manual and the SCU-17's wiring; munin recorded in USB,
   never in DIG). Once the radio is on and gale-rx has recorded a minute on a tuned channel, the
   FLAC must hold band noise, not near-silence. Its RMS must be well above that of a recording
   made with the antenna off (gale_flac.read_flac, then RMS over the samples). If it is
   near-silence, stop gale-rx: the DATA jack's level or the SCU-17's routing in DIG needs a look
   before any net is recorded.

## 4. Decoding

Each closed recording goes in a queue. Net recordings go before park recordings, and within a kind
the oldest goes first. One decoder process runs at a time (`gale_rx.py decode FILE`), at nice 19,
I/O class idle.

- **The decoder runs in its own systemd user unit**, `gale-rx-decode.service` (`decode-unit`),
  started with `systemd-run --user --collect --description="gale-rx decode"`. It sits outside
  gale-rx's cgroup, so stopping or restarting gale-rx does not kill a decode and make it start
  over. Before this, every restart killed the running decode (`KillMode=control-group`).
- **The unit's settings** (`DECODE_UNIT_PROPS`) keep the capture first:
  - `Nice=19`, `IOSchedulingClass=idle` and `CPUWeight=idle`: below everything else for CPU and I/O.
  - `MemoryHigh` and `MemoryMax`, from `decode-memory-high` and `decode-memory-max` (default 4G
    and 6G, section 7), with `OOMScoreAdjust=500`: when memory runs out, the decoder is killed,
    not the recorder. A host with less memory sets its own. **Measured**: the decode of the 53 min net recording below
    peaked at 2.9 GB (`memory.peak` of its scope, page cache included), at the 48 kHz to 8 kHz
    conversion. A 65 min recording, the longest the hour split makes, peaked at 3.43 GB
    (3.20 GiB) with Appendix C in pieces, measured on a DigitalOcean host under these settings
    (check 9 below), without reaching `MemoryHigh`.
  - **Measured** on munin: every one of these took effect in a user transient unit (`memory.max`,
    `memory.high`, `cpu.idle` = 1, `oom_score_adj` = 500, nice 19).
  - `StandardOutput=null`, `StandardError=null`, and the fixed description: the journal never
    sees a file name.
- **One decoder at a time.** systemd refuses a second unit of the same name. A restarted gale-rx
  finds the running unit (`decode-adopted`) and waits for it, asking every 10 s. `decode` also
  holds an flock on `decode.lock` in the private store, so a second decoder is refused however it
  was started (`decode-refused-busy`, exit 2).
- **The queue is checked against the disk before every decode is chosen** (`Runner.drop_settled`).
  The queue lives in memory from the moment a file is queued, and the disk can change under it.
  - A queued file whose results now exist is dropped (`decode-skip-done`). Another decoder
    finished it: the unit this gale-rx adopted, or a decode run by hand.
  - A queued file whose FLAC has gone is dropped too (`decode-skip-gone`). The buffer mover never
    takes a queued file (§7a); the line covers a FLAC removed by hand.
  - **Why.** On 2026-11-23 the gale-rx then installed (892bc10) popped its queue with no such
    check, and held no `decode.lock`. Its own decoder ran one file from 19:13Z to 22:06Z.
    Meanwhile a coordinator's scratch script ran the installed `gale_rx.py decode` on three files
    in that queue: `gale-rx.log` has their `decode-ok` at 20:19-20:55Z, with no `decode-start`
    from gale-rx. The script also wrote a `.reencode.json` beside each (§8). At 22:06Z gale-rx
    reached the three and logged `decode-failed` (FileNotFoundError) for each: their FLACs, and
    their results, were gone.
    - **What removed those FLACs is NOT DETERMINABLE.** The archive timer could not have taken
      all three before 22:06Z. It runs hourly at :17, up to 5 min late, and takes a set only 30
      min after its results. At the 21:17Z run the results written at 20:53Z and 20:55Z were
      too young. A hand run of the archive, or something else, took them.
    - Since c497b3e the results check would have caught the files while their results stood.
      The FLAC check catches them once the whole set has gone, results and all, whatever took
      it.
- **A recording that has gone is skipped with one line.** `decode` on a FLAC that is not there,
  or that leaves during its decode, logs `decode-skip-gone` and exits 0. It does not log
  `decode-failed`, and it writes no results beside a FLAC that has gone. gale-rx does not queue
  it again.
- **When systemd does not cooperate:**
  - When `systemctl` cannot say whether the unit runs, gale-rx logs `DECODE-UNIT-UNREADABLE` once
    and runs decoders as its child until it restarts. It does not wait for ever. The lock still
    keeps one decoder at a time.
  - When `systemd-run` fails, gale-rx runs `systemctl --user reset-failed` on the unit once
    (`decode-unit-reset`) and tries again. If that fails too, it logs `decode-unit-failed` and
    waits 300 s (`UNIT_RETRY_S`) before the next try.
- **A decode that ends without results** (failed, killed, or refused while another ran) is queued
  again without a restart (`decode-requeued`). It waits 60 s times its tries, and other files go
  first. After 3 tries gale-rx logs `decode-gave-up`, and the file waits for gale-rx's next start
  (`queue_undecoded`). A file whose FLAC has gone is not queued again.
- **A decode whose Appendix C pass left a gap gets one automatic re-decode.** A gap is a
  non-empty `appc.not_covered_s`: a piece, or the whole-file run, did not exit 0.
  - The decode writes `"gap_redecode": "pending"` into its results. gale-rx does not count such
    results as settled. It queues the file again at once, with no try counted
    (`decode-gap-requeued`), and also at its next start, from the same two days of day folders.
  - The next decode of the file, automatic or by hand, finds `pending` (or `done`) in the
    results it replaces and always writes `"gap_redecode": "done"`. That ends it: no decode
    asks for another, so it never loops. When that decode still leaves a gap, it logs
    `decode-gap-kept` with the spans in seconds, and the gap stays in the results.
  - A re-decode that is killed before it writes its results leaves `pending` in place. That
    counts as a try, as for a decode without results (3 tries, then the next start).
  - Results that cannot be read count as settled, as before.
  - The buffer mover leaves a queued set where it is (§7a), so a `pending` set waits for its
    re-decode in the buffer.
- `decode-unit = none` runs the decoder as gale-rx's child instead (ionice `-c3`, nice 19, set on
  the child), as before. A stop or restart kills it. So does a host without `systemd-run`, which
  gale-rx logs as `decode-unit-unavailable`.

The schedule copy runs as gale-rx's child, at nice 19 and I/O class idle. The capture chain (arecord and the reader that writes the FLAC) runs at the unit's
**Nice=0**, above everything else gale-rx starts.
It gets a 2 s ALSA buffer (`--buffer-time=2000000`) and a 1 MB pipe: about 10.9 s of mono, or
5.5 s of stereo.

munin's RLIMIT_NICE is 0 (**measured**, `ulimit -e`), so nothing in the unit can go below nice 0.
The capture therefore shares nice 0 with munin's other default-priority processes.

**Overruns.** Each overrun arecord reports is placed in the recording by the audio written so far,
plus what is still in the pipe. It goes in the sidecar's `overruns` with that offset (`s`), its
length (`ms`) and a window (`window_s`): 1 s each side, plus its length. arecord reports an overrun
only when it next reads, which can be up to one ALSA period (0.5 s) later. The decoder marks every
110A message, preamble and burst candidate whose time span overlaps a window as
`"unreliable": "overrun"`, naming each overrun's `offset_s` and `ms`. It also counts the ALE words
inside a window (`words_in_overrun`), and puts the totals in the results (`overruns`,
`unreliable`). A dropped stretch of samples shifts everything after it: a 110A decode across one
can fail, or can come out wrong.

**Health.** Every hour (`health-every-s`), `health-hourly` logs the overruns in the last hour
(`overruns_1h`), the total since start, whether recording is running or paused, the CAT state, the
decode queue's length and free space.

The decoder writes a temporary 8 kHz mono WAV into the work directory, mode 700. It removes that
file by its exact path when done. The work directory is `work-dir`, else `GALE_RX_WORK`, else `work` in the private store. The
install writes `GALE_RX_WORK` into the unit only when it is given to the install: the live unit
outlives the session that installed it, so its work directory is never a session's job directory.
gale-rx passes `GALE_RX_WORK` on to the decode unit. The
decoder then runs these passes:

- **110A (m110a_rx), on USB.**
  - m110a_rx's AUTO receiver fails when the preamble starts more than about 0.2 s into its buffer
    (modem fbe0089, per the scanner's owner). So gale-rx first finds candidates: m110a_rx's AUTO
    pass over 300 s chunks (`tools/m110a_check.py`), plus burst onsets in the 300-3000 Hz band,
    refined to 50 ms.
  - Each candidate gets a copy cut 0.1 s before it. The copy is decoded with the offset search
    (`m110a-offsets`, default 0, -50, 50, -100, 100 Hz), which stops at the first offset that
    decodes.
  - **The copy ends where the candidate's signal ends**, not `m110a-max-message-s` later.
    - The end is that of the burst covering the candidate, chained through every later burst that
      starts within 10 s of it (`CUT_PAD_S`), plus 10 s. A message the burst finder splits at
      fades is one span.
    - The copy is at least 20 s (`CUT_MIN_S`) and at most `m110a-max-message-s` (300 s).
    - A candidate no burst covers (a preamble too weak for the burst finder) keeps the full
      300 s copy.
    - **A shorter copy that shows 110A but does not decode it whole is decoded again at full
      length** (`"recut": true` on the candidate), and the full copy's result is kept.
      - The recut runs inside the same decode, before `STEM.results.json` is written
        (`_decode_all`, then `_decode`). It never puts the file back in the queue. So the buffer
        mover, which never takes the file in decode (§7a), cannot take a FLAC that still waits for
        its recut.
      - "Shows 110A" means m110a_rx reported a message at some offset. "Whole" means every success
        reached its EOM, or ended more than 1 s (`CUT_EDGE_S`) before the copy's end.
      - So a long message that fades for longer than 10 s, or a short burst on a busy net where the
        burst finder's floor sits at the signal, is not cut short.
      - A copy in which m110a_rx saw nothing at any offset is not cut again: the full copy starts on
        the same samples.
    - **A candidate inside a silent copy is not decoded again** (decoder layer, `_decode_all`).
      - A silent copy is an earlier candidate's copy `[a0, end)` in which m110a_rx reported no
        message at any offset. m110a_rx scans the whole of its input for preambles, at any start
        time (modem `m110a_rx/main.cpp`, header), so a preamble that starts inside it would have
        shown as a message there.
      - So a later candidate is skipped when its own copy would start at or after that copy's
        `a0`, and the candidate lies at least 10 s (`SILENT_GUARD_S`, over twice the 4.8 s of a 75L preamble)
        before that copy's `end`. Near the end, a preamble may run past the copy, so such a
        candidate is decoded as before.
      - The results count them: `skipped_in_silent_copy` in `m110a`. A skipped candidate is not
        listed in `candidates`.
      - Why: in a bursty band with no 110A, the bursts chain into one span, and every burst's own
        copy ran to `m110a-max-message-s`, overlapping the copy before it. **Measured** on Har,
        2026-11-29 (issue #27): one 1547 s park recording gave 186 burst candidates, 31281 s of
        copies per offset and five offsets each. At 25 s per 300 s copy (0.085 per audio second
        and the I/Q conversion) that is about 3.7 h for the 110A stage alone, against 26 min of
        audio. Every recording after it waited in the queue. With the skip, the same recording
        needs 13 copies, 1374 s per offset (counted from its own bursts and cut ends, not timed).
      - m110a_rx's chunk pass over that recording, at offset 0, reported no message, and the
        first two candidates' copies reported none at any offset (**measured** on Har).
    - Before this, every burst on a net (mostly ALE) cost five 300 s decodes.
    - **Measured** on a validation clip (below): a 300 s copy can also decode later messages in
      it, after a first message that decodes. Each of those has its own candidate, so the shorter
      copies find the same messages from their own starts. The 300 s copy also cut short a
      message that began late in it, and got 540 B of it. The capped copy got 630 B, and the 540 B
      are a prefix of the 630 B.
  - Mode names are m110a_rx's own (`600S`, `1200L`, `1200H`, ...).
  - **Content check.** 110A carries no CRC, and m110a_rx's `success=1` comes from probe quality,
    not from the bytes. So after every success, gale-rx runs the modem's own re-encode check
    (`test/rx/reencode_check.py`), installed from the same modem commit as m110a_rx, together with
    `modem_tx_wav`.
    - **`tools/content_check.py` reads the script's lines, so the two come from one modem commit.**
      A stage of `scripts/install.sh` that installs the script also replaces each installed
      `content_check.py`. A new reader beside an old script fails the message as `check failed`
      where it needs a line the script does not print. An old reader beside a new script does not
      read the new verdicts.
    - **The check runs on the copy gale-rx decoded the message from**, `[a0, end)` (`cut_s` in
      the content results), at the same offset: the capped copy, or the full one after a recut.
      It decodes, re-encodes the bytes with the modem's TX, and compares data symbols with probe
      symbols, per interleaver block. It runs once per copy and offset, and its output is read per
      message, matched to gale-rx's by start (within 0.5 s).
      - **Why the same copy.** m110a_rx ends a message without EOM where the signal stays under a
        level for 1.5 s, plus 0.5 s (modem `m110a_rx/main.cpp`, `decide_end`). It sets that level
        from the audio before the preamble. With five or more 0.1 s blocks of it inside the 3 s
        before the preamble (measured: 0.7 s of copy before it gives them, 0.5 s does not), the
        level is the noise plus 0.35 of the way to the preamble's power. If the preamble is not
        1.4 times that noise, there is no level, and the message runs to the copy's end. With
        fewer blocks, the level is 0.45 of the preamble's power. A copy that starts elsewhere can
        end the message elsewhere and decode a different number of blocks.
        Before this rule the check cut its own copy, from 0.1 s before the message to 1 s after
        it. So it had no noise reference. Where gale-rx's copy began at a burst's onset, before the
        preamble, the check ended a message without EOM at a fade that gale-rx's decode rode
        through. It then decoded one block fewer, a prefix of gale-rx's bytes, and called that
        "other bytes". More tail could not help, because m110a_rx ends the message itself. On the
        same samples, the check's m110a_rx decodes what gale-rx's did.
      - **Measured** with the real decoders (modem a971177), on a synthetic 300L message cut
        mid-message (no EOM), with 0.8 s of key-up before the preamble and a 4 dB fade in the
        third block. The old cut gave 2 blocks and "other bytes", against gale-rx's 540 B. The
        same copy gives 3 blocks and `content ok`. On a 300 s copy, the longest, the check took
        62 CPU-s and 1.5 GB at its peak.
    - The results keep `probe_agreement` and `data_agreement` per block, and the smallest
      `data_minus_probe`.
    - **The check compares whole interleaver blocks only** (a block lasts as long as the preamble,
      so 180 B in 300L, 22.5 B in 300S and 11.25 B in 150S). Unless the check prints its tail
      blocks, the bytes of a last block that is not whole are never compared with the signal. So
      every verdict the check reaches keeps the coverage beside it:
      - `checked_bytes` (the bytes that end inside the whole blocks, or every byte with tail blocks)
        of `payload_bytes`;
      - `checked_blocks` of `payload_blocks`, where a last block that is not whole counts as a
        block, so 450 B of 300L reads 2 of 3, never 2 of 2;
      - `partial_last_block_bytes`, the bytes that end in that block, when there is one: 90 for
        450 B of 300L, 5 for 50 B of 300S.
    - The verdict is **`content ok`** when the check decoded the same bytes as gale-rx, in the same
      mode, every byte lies in a whole block or a tail block, every block passes, and so does the
      last bits check where the check prints one (below). A block passes on its window
      verdict `real` when the check prints window verdicts (below). From a check that prints none,
      a block passes when its data agreement is within 0.03 of the probe agreement, or above it
      (`CONTENT_FIT`). That flat rule is the modem side's old yardstick: under about 0.5 % bit
      errors.
      Superseded 2026-11-24: until then `content ok` did not need every byte in a whole block; a
      last block that is not whole, never compared, was allowed.
      Superseded 2026-11-25: until then the flat 0.03 rule applied beside the window verdicts, so
      right bytes with every window `real` came out `content wrong`, with no `why`.
    - The verdict is **`content ok on the whole blocks only`** when the same holds for every whole
      block, but a last block that is not whole was never compared. Only the first
      `verified_bytes` are verified.
    - The verdict is **`content ok on a prefix`** when the check decoded a strict prefix of gale-rx's
      bytes and every checked block passes. Only the first `verified_bytes` are verified.
    - The verdict is **`content wrong`** when a checked block fails, on the whole payload or on a
      prefix.
    - The verdict is **`not checked`** when:
      - the tool is not installed;
      - the check failed: `why` starts `check failed`, with the reason (see below);
      - the check ran to its end and found no message at gale-rx's start;
      - no whole block was checked (a mode without probes, or too short);
      - the check decoded other bytes than gale-rx did, meaning different at any position, longer
        than gale-rx's, or in another mode (`check_bytes` gives its length).
      A prefix is recognised by the sha256 prefix of gale-rx's first bytes, as many as the check
      decoded.
    - **A check failure stays with the messages it touched.** One run of the check covers a copy,
      and so every message in it. The check prints each message only when that message is done.
      - When the check crashes (for example, the modem's check raises `TypeError` when no data
        start fits a whole block), times out (`CONTENT_TIMEOUT_S`, 3600 s), or cannot start, the
        messages it printed before that keep their verdicts.
      - A message it never reached is `check failed: <reason>`, never "no message". A stopped run
        is no evidence that a message is absent.
      - A message whose lines do not add up is `check failed` on its own. The check prints one row
        per whole block of its bytes, and none for a message it skips, so too few or too many rows
        count. The other messages in the copy keep their verdicts.
      - A failure never fails the decode.
    - **What `real` means.** A message is `"real": true` only when the check verified every byte of
      it: the verdict is `content ok`, and `verified_bytes` equals `payload_bytes`. An overlapping
      overrun is marked separately (`"unreliable": "overrun"`), beside the verdict.
      - `verified_bytes` is how many bytes, from the first, the check vouches for: all of them on
        `content ok`; 0 on `content wrong`. On `content ok on the whole blocks only`,
        `content ok on a prefix` and `content not verifiable`, a byte counts only if all its coded
        bits are in blocks that were judged and, after an open last bits check, only if it ends before
        the open bits. The K=7 code carries a data bit into the coded bits of
        its own step and the next 6, so the last byte of a block is also coded into the next one:
        when that next block was not judged, the count stops before that byte. It is never more
        than `checked_bytes`. A reader shows that prefix as verified and the rest as unverified,
        never the message as real.
      - Superseded 2026-11-24: until then `real` was set on `content ok` with a last block left
        unchecked, and vouched for `checked_bytes` only. An adversarial review of a candidate modem
        build (59818c2, not deployed) produced, through gale-rx's own decode, a 300 B 300L message
        with its one 180 B block fitting and bytes 185 on wrong, all in the unchecked tail, marked
        real. The bullet below records the reasoning that rule rested on.
    - Superseded 2026-11-24 (see above): **A last block that is not whole, left unchecked, still
      allows `real`.**
      - Almost every message has one. A message's length is whatever the sender sent, and an EOM
        message is cut at the EOM, so only a length that falls on a block edge has none. Holding
        `real` back for it would leave `real` false on nearly every genuine message, and the flag
        would carry no information.
      - The whole blocks before it are the evidence that the decode follows the signal. The
        tail's size is recorded (`partial_last_block_bytes`), so nothing presents it as checked.
      - A reader who needs every byte verified reads `checked_bytes == payload_bytes`, not `real`.
    - **`content ok on a prefix` is not real.**
      - Here the two decodes of one copy disagree: the check's decoder, on gale-rx's own samples,
        gave fewer bytes. That is a reason to doubt the decode, not a limit of the check, and it
        can leave whole blocks unchecked, not only a partial one.
      - A reader may trust the first `verified_bytes` bytes, and no more.
    - **A fade inside a checked block is NOT caught today.** The check prints one probe and one data
      agreement per interleaver block (4.8 s in a long mode), averaged over the block. A fade
      lowers both together, and a few wrong bytes move the data agreement by about 0.001 to 0.01.
      Measured through gale-rx's decode, with every byte in a whole block (so the rule above does
      not help):
      - the reviewer's case B (candidate 59818c2, 300L, 10 dB, a -15 dB fade for 3 s): 12 wrong
        bytes inside the one checked block, which read probe 0.911, data 0.898: `content ok`;
      - installed 1af44e2, 1200L, 720 B, a -15 dB fade for 1 s: wrong bytes with blocks
        (0.906, 0.894), (0.901, 0.902) at 10 dB, and (0.988, 0.987) with one wrong byte at 20 dB:
        `content ok`, and real.
      No per-block floor separates (0.988, 0.987) from a clean block. Measured 2026-11-24 on 536
      synthetic messages through gale-rx's decode (AWGN 0 to 20 dB on every standard mode, and
      fades of -10 to -30 dB for 1 to 3 s, on 1af44e2 and 59818c2): 19 messages with wrong bytes
      had every byte in fitting blocks. Even clean AWGN gives one (600S at 0 dB, 1 wrong byte,
      blocks around 0.92 / 0.93). A floor on probe or data agreement that rejects no right
      message catches at most the two deepest-fade 1200L cases, by a margin of 0.005, so none
      is applied. A test that can needs rows
      inside the block from the check. That change belongs to the modem's check, not to gale-rx.
      Until it lands, `real` on a long-interleave message means "every byte lies in a block that
      fits on average", not "no byte is wrong".
    - **The window check, when the installed check prints it** (modem branch
      `fix/reencode-check-fade`, not installed when this was written). The check adds lines and
      leaves the old ones byte-identical. gale-rx reads three kinds:
      - `  block N window check: ...; verdict real`, or `verdict NOT REAL: <why>`, one per block. The
        check counts data symbols that are far off where the probes around them are not, per 8-frame
        window. It does this for every whole block and every tail block.
      - With `eom=1`, `  tail block N (...)` lines, numbered on from the whole blocks. They cover the
        data's last partial block, the EOM, the coder flush and the zero padding. Under one whole
        block, the old `not checked (no whole block)` head is followed by its own
        `  tail check (...)` line.
      - `  tail not checked (...)`, when the signal ends before the last block does.
      - `  last bits check (block N): ...; verdict ...`, when the bytes fill whole blocks and no
        tail block follows. The last data bits have only part of their coded bits in those blocks,
        so the check compares the claimed ending with every other one. The verdict word goes into
        `last_bits_verdict`. `NOT REAL` makes the message `content wrong`, with `why`
        `last bits check NOT REAL`. `NOT VERIFIABLE: the last N data bits: ...` makes it
        `content not verifiable`, with `why` `last bits check NOT VERIFIABLE in the last N data
        bits`, and `verified_bytes` stops before those bits. A message that needs the line and
        lacks it fails as `check failed`.
      gale-rx keeps `window_verdicts`, `tail` (`checked` or `not checked`) and `tail_blocks` in the
      content results, and acts on them:
      - The window verdicts decide, and the flat 0.03 rule does not apply. With every whole block
        and every tail block `real`, a block or tail block whose data agreement is more than 0.03
        under its probes' still passes;
        `data_minus_probe` still reports it. The flat rule judges only output from a check with no
        window lines. So a change in how the check computes the agreement numbers (the modem's
        probe phasing, say) does not move a verdict while it prints window verdicts.
        **Measured** 2026-11-25 with modem 548cc27, through this gale-rx's decode, on the
        adversarial review's 96 recordings (135 messages with success, 126 of them right bytes).
        Five verdicts moved, and no other: one right 2400S message from `content wrong` to real;
        three right messages (150S, 600S, 150S) and one 2400S message with wrong bytes (13 of
        180 wrong, 20 missing) from `content wrong` to `content not verifiable`. Right bytes
        real: 83 before, 84 after. Right bytes `content wrong`: 6 before, 2 after, both NOT REAL.
        Wrong bytes real: 0 before and after.
      - Any `NOT REAL` makes the message `content wrong`, and `why` names the blocks.
      - `verdict NOT VERIFIABLE: <reason>` (modem branch `fix/reencode-tail-rejects`, not merged when
        this was written) means the block shows no far-off symbols, but at that block's SNR a
        one-byte error would not have shown either. With no `NOT REAL` anywhere, any such block
        makes the message **`content not verifiable`**: not real, and not wrong, because the bytes
        may well be right. `why` names the blocks. `verified_bytes` is the bytes coded wholly into
        the blocks before the first such block. `NOT REAL` anywhere still makes it
        `content wrong`. So `real` from the window check means that a small error would have shown.
      - A verdict word other than `real`, `NOT REAL: ...` and `NOT VERIFIABLE: ...`, or a block with
        two verdicts, fails the message as `check failed`. That holds even when it is the only
        block, so an unknown verdict is never read as a pass.
      - With every whole block and every tail block fitting and `real`, `checked_bytes` and
        `verified_bytes` are the whole payload, so the message is real. That holds under one whole
        block too.
      - `tail not checked`, or no tail (`eom=0`), keeps `content ok on the whole blocks only` when
        the last block is not whole. When the bytes fill whole blocks, the last bits check decides.
      - Lines that do not add up fail the message as `check failed`. That covers a block without its
        window verdict, tail blocks out of sequence, or a `tail check` line with no tail block.
      - A check without the window lines gives the verdicts above it, unchanged. A check without the
        last bits line fails a message that needs it.
      - With `eom=1` and neither tail lines nor `tail not checked`, the tail counts as unchecked.
      - **Measured** 2026-11-24 with the modem check at `fix/reencode-check-fade` f8b023f, through
        this gale-rx's decode, on the 536 messages above and 30 more of random length with EOM
        (all ten standard modes; 6 to 20 dB, a third faded; on 1af44e2 and 59818c2):
        - 536: wrong bytes real 21 on main, 19 strict, 2 with the window check. Right bytes real,
          clean: 213 of 229 on main, 225 with the window check, because checked tails now verify
          partial blocks. Faded: 145 of 153 on all three.
        - The 30 random-length messages, on each decoder: no wrong bytes real.
        - Still real with a wrong byte: 600S at 0 dB AWGN (1 byte), and 2400S at 20 dB with a
          -10 dB/2 s fade on 59818c2 (1 byte).
        - Right bytes not real:
          - two 2400S 540 B messages (3 whole blocks) at 8 and 14 dB AWGN. Their tail block, the
            EOM, flush and padding only, read data 0.037 and 0.038 below the probes: probes 0.838
            and 0.965, where whole 2400S blocks read about 0.93.
    - The results count `real` and `content_verdicts`. The check prints and keeps only lengths and
      sha256 prefixes. Its files go in the work directory and are removed by exact path.
- **ALE (ale-rx)**: hard decisions, then `--soft`. The words go to a private `.ale-hard.jsonl` or
  `.ale-soft.jsonl`.
  - Net recordings get `ale-offsets-net`, empty by default, which means ale-rx's own 9-offset
    search (the net-rx pass).
  - Park recordings get `ale-offsets-park`, default `0`.
- **110D (m110d_rx --stream --max-message 610)** over the whole file. Both offline
  paths allow a 600-second scanner capture, two seconds of pre-roll and eight
  seconds of margin. A forced net recording may last longer. A decoder
  `stream_note=cut` is retained and counted. Its bytes stay withheld even if
  the report also claims EOM. The live limit stays unchanged.
  The scanner hook also uses stream mode
  on its closed WAV after correcting the ALE offset. Both paths keep per-burst times, WID,
  interleaver, quality and EOM. The scanner's former single-message summary is now
  `m110d.messages[]` with an acquisition count in `m110d.acquired`. Read payloads through
  `verdicts[]`. Only a decoded block with valid WID, DCD, EOM and matching nonzero byte count
  can supply a payload. Missing EOM stays visible as a failed verdict. No payload text appears
  in the report. A malformed block sequence fails the pass.
  Set `M110D_BIN` to the absolute directory containing `m110d_rx` and `m110d_tx` when running
  `ctest -R m110d_stream` to include the generated WAV/FLAC replay.
- **110B Appendix C (appc_rx)** over the whole file: the receiver in `third_party/m110b-appc`,
  built here as the `appc_rx` target and installed by `scripts/install_rx_sched.sh`. It runs when
  `appc_rx` is in `bin-dir`; without it the results say `"appc": {"missing": true}`.
  - The results keep, per burst, the mode, start and end, block SNR and BER, EOM, end reason,
    variant, `clean` and `received`. A burst is received when it is clean (EOM found and every
    interleaver block inside the receiver's calibrated limits; the waveform has no CRC;
    `third_party/m110b-appc/docs/RESULTS.md`) and its payload was written: a clean burst whose
    payload write failed carries `"payload_note": "payload write failed"` and is not received, nor is
    one whose payload is empty (`"payload empty"`).
    `detected` counts every burst, `received` the received ones.
  - The pass is `ok` only when every appc_rx run exited 0, every output line was JSON, no run
    reached the burst cap and no clean burst's payload write failed. `exits` lists each run's exit (one for
    the whole file, one per piece), and `exit` is the worst of them: a signal (negative) is worse
    than a nonzero exit. `not_covered_s` lists the spans of the runs that were not ok, where bursts
    may be missing. `notes` says so, and counts output lines that are not JSON
    (`lines_not_json`), clean bursts whose payload write failed, and any run that reached
    appc_rx's cap of 1000 bursts.
  - Only a received burst's payload is kept, as `STEM.appc.N.bin`. appc_rx writes its payload files
    into a private directory in the work directory; gale-rx reads only files in that directory and
    removes it by exact path, whatever happens.
  - appc_rx holds the whole file in memory, about 0.4 GB per 1000 s of 8 kHz audio (830 MB and
    36 CPU-s for a 2036 s file on saga). A recording longer than `appc-piece-s` (default 1800) is
    decoded after the passes below, one piece at a time, with pieces overlapping by
    `appc-overlap-s` (default 600); gale-rx refuses to start, or to decode, unless `appc-overlap-s`
    is over 0 and `appc-piece-s` is at least 60 s more (the step between pieces). A burst is taken from the piece it starts in, unless it
    starts more than 0.5 s into the overlap; a burst longer than the overlap that starts near a
    piece's end is cut short. A burst from one piece that starts within 1 s of a burst kept from
    another piece is that burst seen twice (bursts of one piece are never merged, and the 1 s is
    measured from the kept burst's first start): the received one is kept, else the clean one,
    else the one with EOM, else the higher mean block SNR (`duplicates_dropped` counts the others).
- **ALE hard, ALE soft, 110D and Appendix C run at once**, beside the 110A work, as children of the one
  decoder, so they share its unit's limits. They read the 8 kHz WAV and nothing of each other.
  - Their output goes to private files in the work directory, which are removed by exact path.
    It is read in the old order, so results and payload numbering are as before.
  - Each must end within 6 h of the decode's start (`PASS_TIMEOUT_S`). A pass that runs past it
    fails the decode (`decode-failed`), and the file is queued again (above). That allows ALE
    soft, about 0.5 CPU-s per audio second (table below), on a 65 min recording a share of
    0.1 core.

The results go to `STEM.results.json` beside the recording, private. Payload bytes go to
`STEM.m110a.N.bin`, `STEM.m110d.N.bin` or `STEM.appc.N.bin` (mode 600). **Results and logs report a payload only by
its size and a 16-hex-digit sha256 prefix.** Before a decode numbers its payloads it removes the
recording's `.N.bin` files that the current results do not name (a decode killed before its
results leaves them); when the results file is there but cannot be read it removes none and
logs `payload-clear-skipped`. After it writes its results it removes only payloads it wrote itself
and its results do not name; payloads an earlier decode wrote are never removed then.

A decoder killed hard leaves its 8 kHz WAV, pass outputs, appc pieces and appc_rx payload
directories in the work directory. The next decoder removes them before it starts, matching only
the names gale-rx gives its own files there; it holds `decode.lock`, so no other decoder of the
store is running. It never follows a symlink and never enters a directory inside a payload
directory. A payload directory that holds a directory keeps it: its files go, and the payload
directory and that directory stay, with no log line [src] `sweep_work`. Any other entry it cannot
remove is logged as `work-sweep-skipped` by its class (never its name) and left, and the decode
goes on.

**Measured cost per stage** on munin, 2026-11-23. The input was one closed net recording of 3200 s
(53 min, mono), copied out of the private store, with the installed decoders (modem 5cc3711).
Each run was timed stage by stage with `getrusage` around gale-rx's own functions; CPU counts the
decoder and its children. Every run was at nice 19, I/O class idle, in its own scope (CPU weight
100), while munin's load average was 8 to 10 on 8 CPUs. Some runs overlapped each other, and other
sessions' decoders ran at the same time.

| Stage | Base, 892bc10: CPU s | Base: wall s | Now: CPU s | Count, lengths |
|---|---|---|---|---|
| 8 kHz conversion | 7.7 | 8.5 | 7.3 | 1 |
| 110A AUTO pass | 224.2 | 270.7 | 223.7 | 12 chunks of 300 s (0.07 CPU-s per audio s) |
| burst onsets | 0.9 | 4.7 | 0.9 | 44 bursts: median 2.3 s, longest 17.1 s, 177 s in all |
| 110A cut decodes | 3180.0 | 5006.0 | 389.7 | 44 candidates x 5 offsets: base copies 300 s (46814 s in all), now 7 to 67 s (5915 s in all) |
| re-encode content check | not run | | not run | no 110A success in this file; on the validation clip about 20 CPU-s per success |
| ale-rx hard | 1588.4 | 1818.1 | runs at once | 0.50 CPU-s per audio s |
| ale-rx soft | 1719.4 | 2275.8 | runs at once | 0.54 CPU-s per audio s |
| m110d_rx --stream | 1015.3 | 1125.5 | runs at once | 0.32 CPU-s per audio s |
| **whole decode** | **7735.9** | **10509** | **4949.8** | now: **2357 s wall** |

- **Before**, the decode of a 53 min net recording took 10509 s of wall time, 3.3 times the
  recording's length.
- **With the cut cap alone** it took 4967 CPU-s and 6549 s, 2.0 times the length: ALE and 110D
  together are 4300 CPU-s.
- **With the cap and the three whole-file passes at once** it takes 2357 s, 0.74 times the length.
  The CPU is unchanged.
- **In the decode unit's own settings** (`DECODE_UNIT_PROPS`, `CPUWeight=idle` among them), the
  present code took 4966 CPU-s and **2292 s, 0.72 times the length**, with the same results. Each
  whole-file pass got about 0.7 of a CPU.
- **Not established:** a full day's balance. Net slots are 38 % of the week (the coordinator's
  figure, not measured here). A net hour now costs about 1.55 CPU-s per audio second. Whether
  munin's idle CPU covers that and the park hours depends on its other load.
- **Same results.** All three runs found the same thing: 44 candidates, no 110A preamble or decode,
  no ALE word in hard or soft (identical empty `.jsonl` files), no 110D acquisition, no payload.
  That is a check of zero counts only, so the 110A change was also checked on a validation clip.
- **Validation clip.** The first 900 s of the same recording, with six 110A messages from the
  modem's `modem_tx_wav` mixed in:
  - 600S and 1200L, strong.
  - 2400S with a 1.5 s deep fade.
  - 1200S at two weak levels, one too weak for the burst finder.
  - 150L of 87 s with deep fades of 1, 3 and 6 s, which the burst finder splits into four bursts.
  - The base found 4 messages, 3 of them `content ok`, in 1183 CPU-s. The capped copies found the
    same 4, with the same sha256 prefixes and verdicts, in 548 CPU-s. With the full recut, the
    present code found the same 4 again in 541 CPU-s, after recutting one candidate. The one difference is the 150L,
    above: the capped copy got more of it.
  - Neither found the weak 1200S messages.
- On the hour file, no capped copy showed m110a_rx any 110A, so the full recut (above) added no
  decode there.

Every hour, `decode-queue-status` logs the queue's length and the age of its oldest file. When
the oldest undecoded file is older than `backlog-h` (default 12), gale-rx logs
`DECODE-BACKLOG-ALE-SKIPPED-ON-PARK`. From then until the queue drains, park recordings are
decoded without ALE, and `results.json` says so.

**Measured end to end** (real decoders): a 1200H burst 7.3 s into a 30 s recording was found,
cut and decoded, and the payload's sha256 prefix matched the bytes sent.

**Real-decoder checks of the Appendix C pieces** (**measured** 2026-11-25 on a DigitalOcean c-8
host: 8 vCPU, 16 GB, Ubuntu 24.04, systemd 255). Each check ran `gale_rx.py decode` with the
real decoders against private stores on the host's scratch. The build was a package of
`fix/appc-pieces`. The result files record neither its commit nor its modem commit.
- **The audio.** It came from the store, with Appendix C bursts mixed in by the receiver's own
  transmitter (`appc_tx`), each from a known payload and scaled to 20 dB over the recording's
  RMS. A burst counts as found when a decoded burst starts within 0.6 s of where it was put. A
  payload counts as right when its sha256 prefix matches the one sent.
- **Two bursts are never received**, in any run, by either build:
  - A 9600S burst: it is found, with EOM, but not clean. The receiver's clean flag needs
    23.5 dB for 9600 (`third_party/m110b-appc/docs/RESULTS.md`), and the mix gives 20.
  - A 3200L burst that the end of the file cuts short.
- **Checks 2 to 8 ran without ALE** (`--no-ale`). Checks 1 and 9 ran with it.

| # | Check | Result |
|---|---|---|
| 1 | A 127 s file, decoded by da8180d (main before the pieces) and by this branch, once as recorded and once with three bursts mixed in | **Pass.** Every other pass's results are identical. The Appendix C bursts are identical: start, mode, `clean` and payload sha256. 3200S and 3200L are received with the right payload. The 9600S is found and not clean. The recording as it was gives no bursts in either. |
| 2 | The 53 min net recording, with ten bursts mixed in, decoded in pieces (1800 s, overlap 600 s) and as one whole file | **Pass.** Both find each of the ten exactly once, with no extra burst. Both receive the same 8 with the right payloads. The bursts include two just before and just after a piece start (1199.7 s, 2400.2 s) and a 20.7 s burst across the first piece's end (1785 s). The pieces run dropped one burst seen twice (`duplicates_dropped` 1). It took 966 s against 858 s whole. The work dir was left empty. |
| 3 | The same, with appc_rx SIGKILLed 2 s into the second piece | **Pass.** The decode ends 0 (`decode-ok`), with appc `ok` false, `exits` [0, -9, 0], `exit` -9, `not_covered_s` [[1200, 3000]] and the note. The three bursts that start inside 1200-2400 s are missing. The other seven are as in check 2: the burst at 2400.2 s comes from the third piece. The work dir is left empty. A decode run again by hand gets all ten, 8 received with the right payloads, and `ok` true. gale-rx, as checked, did not queue such a file again by itself, because it had results. It now gives the file one automatic re-decode (above). |
| 4 | The whole decoder SIGKILLed (its process group, as systemd stops the unit) 3 s into the second piece, with decoys in the work dir | **Pass.** The decode ends -9, with no results. It leaves its 8 kHz WAV, the piece WAV, the piece's `.out` and its payload directory. The next decode ends 0, with `ok` true and 8 received, and removes those four. It leaves every decoy whose name is not its own: a suffix, a prefix, a 7-character name, `.out.bak`, `notes.txt`. A symlink named like its WAV is removed, and its target file is unchanged. A symlink named like a payload directory is removed, and its target directory and file stay. A directory named like its WAV stays. A payload directory holding a directory loses its own file and keeps the inner directory and its file. |
| 5 | Stale payloads beside a recording: no results; old results naming one; results unreadable | **Pass.** With no results, the stale `STEM.appc.N`, `.m110a.N` and `.m110d.N` files are removed. With old results naming `STEM.appc.7.bin`, that file stays and the others go; the new results name 1 and 2, and 7 is left beside them, never removed. With unreadable results, nothing is removed, and `payload-clear-skipped` is logged. Each time, names that are not exactly `STEM.KIND.N.bin` stay: another stem, `APPC`, `.x.bin`, `.bin.keep`, `STEM.appc.bin`, and a directory named `STEM.appc.9.bin`. |
| 6 | A decode run again by hand on a decoded file | **Pass.** The bursts are identical, and so are the payload names and sha256 prefixes. Every payload is named by the results, and the work dir is empty. |
| 7 | A second decode on the same store while one runs | **Pass.** A second decode, of another file or of the same one, exits 2 with `decode-refused-busy` and writes no results. A decode on another store runs (0). The first one ends 0, with appc `ok` and 8 of 10 received. |
| 8 | Bad `appc-piece-s` / `appc-overlap-s`: 0/0, 1800/0, 1800/-5, 1800/1790, 1800/1741, abc/600, nan/600, inf/600, 1800/inf, empty/600 | **Pass.** `decode` and `run` both exit 2 (`refused`). No results are written. A stale payload and a work-dir leftover are both kept. 1800/1740 (a 60 s step) is accepted. |
| 9 | `memory.peak` of a full decode, ALE on, in a system unit with the decode unit's settings (`MemoryHigh=4G`, `MemoryMax=6G`, `OOMScoreAdjust=500`, nice 19, I/O idle, `CPUWeight=idle`), run alone | **Pass.** The 1795 s file (one appc run) peaked at 1.99 GB (1.85 GiB) and took 833 s. The 3900 s file (65 min, three pieces) peaked at 3.43 GB (3.20 GiB) and took 2170 s. Both had `memory.events` high, max and oom at 0, and swap 0. Every mixed-in burst was found once, and every one that is received was received with the right payload. `MemoryHigh` (4 GiB) sits 0.8 GiB over the 65 min peak. |

The modem is this repo's own source, `third_party/m110-modem` (imported from `pennington_m110a_demod`;
`third_party/m110-modem/IMPORTED.md`), built from the same archive or tree as the rest. There is no
modem commit to set: a modem fix is a commit to this repo, then a reinstall, then
`systemctl --user restart gale-rx`. `BUILD.json`'s `modem_commit` is the git tree hash of
`third_party/m110-modem` (12 hex digits).

## 4a. The CPU budget on Gangleri, and the decode limits

**Measured** on saga, 2026-11-26: an Intel Core i5-8600 (6 cores, 3.1 GHz, 4.3 GHz turbo,
Coffee Lake), at nice 19 and I/O class idle while saga carried its own load. CPU is user+sys from
`getrusage` (RUSAGE_CHILDREN), so it is CPU time and holds under any load and at any nice level.
The decoders were modem **907a484** (the m75 fix; 0f7dacb is not in it) and this branch's ale-rx
and appc_rx. Every input was synthetic, made with the transmitters (`modem_tx_wav`, `appc_tx`,
`make_ale_wav`) and the modem repo's 110D interop files, in white noise: no recording of the
air. `tests/bench_gale_rx_cpu.py` makes and times all of it.

**Scaled to Gangleri** (i5-9500: 6 cores, 3.0 GHz, 4.4 GHz turbo, the same Coffee Lake core and
9 MB cache): x 0.98, the ratio of the single-core turbo clocks (4.3 / 4.4). That is an
**inference** from the specifications, not a run on Gangleri: no load was put on Gangleri beside
its scanner. Take it as +/- 5 %.

Per decoder and mode (a burst in noise, decoded as gale-rx runs that decoder; CPU-s per audio-s
over the whole file, burst and padding):

| Decoder | Mode | CPU-s / audio-s |
|---|---|---|
| 110A `m110a_rx` AUTO, 1 offset (its 75 bps acquisition, the m75 scan, included) | 75S / 75L | 0.235 / 0.276 |
| | 150S / 150L | 0.348 / 0.422 |
| | 300S / 300L | 0.353 / 0.409 |
| | 600S / 600L | 0.299 / 0.392 |
| | 1200S / 1200L | 0.233 / 0.357 |
| | 2400S / 2400L | 0.208 / 0.353 |
| | noise only (a candidate that is not 110A) | 0.085 |
| 110D `m110d_rx --stream` | 150 to 9600 bps, SHORT | 0.24 to 0.27 |
| 110B App C `appc_rx` | 3200S, 3200L, 4800S, 6400S | 0.025 to 0.029 |
| ALE `ale-rx`, net (its own 9 offsets) | hard / soft | 0.467 / 0.516 |
| ALE `ale-rx`, park (`--offsets 0`) | hard / soft | 0.142 / 0.159 |
| 48 kHz to 8 kHz conversion | | 0.001 |
| **Recording**: the FLAC write of gale-rx's loop (libsndfile, level 0.5), noise input | mono / stereo | **0.0007 / 0.0013** |

**The budget figure: gale-rx's whole post-net decode.** One 60 min synthetic net recording (48 kHz
mono FLAC, kind net, closed). Over white noise it holds the twelve 110A rates (75S to 2400L, 15 dB),
three 110D bursts, two App C bursts (20 dB) and ten ALE exchanges of four calls (12 dB): 27 placed
in all. `gale_rx.py decode` ran it with the real decoders and the content check, with every offset
search gale-rx applies (5 offsets on each 110A candidate that does not decode at the first):

| | saga | Gangleri (x 0.98) |
|---|---|---|
| CPU | **5075 CPU-s** | 4970 CPU-s |
| per audio second | **1.41** | 1.38 |
| wall, no quota (the four whole-file passes at once) | 1705 s | |
| wall at the decode unit's `CPUQuota=150%`, at least | | 3315 s (55 min) |

It found all of it: 49 110A candidates, 12 messages decoded, 10 of them `real`; 3 of 3 110D
acquired; 2 of 2 App C received; 160 ALE words hard and 160 soft. munin's figure from 2026-11-23
(modem 5cc3711, a real net hour with no traffic) was 1.55 CPU-s per audio-s. The terminal
coordinator's measurement of 907a484 against 548cc27 on munin will cross-check this one.

A park hour was not run whole. From the rows above it is about 0.67 CPU-s per audio-s on saga
(ALE at offset 0: 0.30; 110D: 0.25; 110A AUTO: 0.085; App C: 0.03; few candidates), so 0.66 on
Gangleri. That is **derived, not measured**.

**On Gangleri, in cores** (6 cores in all). The scanner's front end was read on Gangleri with
`ps` on 2026-11-26 (ale-scan 1.34, sdrplay_apiService 0.43). The RSP2 scanner's ALE decode
moving onto Gangleri's own engine is Tyr's figure: 2.7 cores on average, 3.8 at peak.

| | average | peak |
|---|---|---|
| scanner: front end (measured) + its ALE decode (Tyr's figure) | 1.8 + 2.7 = **4.5** | 1.8 + 3.8 = **5.6** |
| gale-rx recording (all day) | **0.01** or less | 0.01 |
| gale-rx decode, the day's average (net slots 38 % of the week, the coordinator's figure: 0.38 x 1.38 + 0.62 x 0.66) | **0.93** | |
| gale-rx decode during a net: the previous recording's decode, if it is still queued | up to 1.5 | 1.5 (the quota) |
| gale-rx decode after a net: the net hour, 4970 CPU-s | 1.38 per hour of net | 1.5 (the quota), for 55 min or more |
| what the scanner leaves | 1.5 | 0.4 |

So the decode fits on the day's average (0.93 of the 1.5 the scanner leaves) and lags at the
scanner's peaks. It cannot take the scanner's CPU:

- **Live receive and recording** run in gale-rx.service at Nice=0. The station profile leaves
  this unit uncapped so a mover running at nice 19 cannot exhaust the live receiver's cgroup
  budget. On Gangleri and Har, the station maps copy the unit from `deploy/units/` and T2
  checks its rendered bytes. The mover runs in its own user unit, `gale-rx-mover.service`,
  at nice 19, I/O idle and a 50% CPU quota, outside the live unit's cgroup (`mover-unit`,
  default `yes`; issue #14). The recorded decoder keeps its separate user unit and limits.
  With `GALE_RX_BACKGROUND_UNITS=yes` (the station units), a local `decode-unit = none` or
  `mover-unit = no` is overridden, and unavailable user units defer work without falling
  back to a controller child.
  To verify this on a station, compare the health timeline over matching windows with the
  mover and decoder active. Record the changes in `nr_periods` and `nr_throttled` from the
  live unit's `cpu.stat` and check the live receive log for stalls in those windows.
- **Decodes** run one at a time, in `gale-rx-decode` (section 4): nice 19, I/O class idle,
  `CPUWeight=idle` (`cpu.idle` = 1: the cgroup gets CPU only when no normal task wants it), and
  `CPUQuota=150%` (`decode-cpu-quota`). A decode is on a closed recording, so it runs between
  captures' segments. At the scanner's peak it gets what is idle (about 0.4 of a core), not 1.5.
- **Defer.** No decode starts while the 1-minute load average is over `defer-load` (5.5 on
  Gangleri), or while the scanner's decode lag is over `defer-lag-s` (below). gale-rx asks again
  every `defer-check-s` (60 s), and logs `decode-deferred` (with `why_code` `load` or
  `scanner-lag`) and `decode-resumed` once each. **Why 5.5**: 6 cores, less half a core. The
  scanner's average is 4.5 and its peak 5.6, so a decode starts at the average and waits through a
  peak. The decode's own threads leave the 1-minute average about 60 s after it ends, which is the
  recheck interval. A decode that is already running is not stopped: `CPUWeight=idle` already puts
  it behind the scanner, and stopping it would restart its 6 h pass clock.
- **The scanner's lag.** Set `GALE_SCAN_LAG_FILE` in the scanner environment to a runtime
  path writable by the scanner and readable by gale-rx. The launcher passes it to
  `ale-scan --lag-file`. The scanner replaces the file every two seconds with JSON
  `{"t": UNIX, "lag_s": S}`, counting audio awaiting decode in the local queue and primary
  engine. Set gale-rx's `scanner-lag-file` to the same absolute path and set `defer-lag-s`
  to the desired threshold. Both settings are opt-in. A missing, unreadable or stale file
  (older than 120 s) leaves the load average as the guard and logs `scanner-lag-unknown` once.
- **Backlog.** If the queue falls 12 h behind (`backlog-h`), park recordings are decoded without
  ALE (section 4) until it drains.

## 5. Install, start, stop

```
scripts/install_rx_sched.sh            # build, install, write the unit, daemon-reload; never enables or starts
systemctl --user start gale-rx         # after the safety check in section 3
systemctl --user stop gale-rx          # closes the recording, stops arecord, releases the port; a decode runs on
systemctl --user stop gale-rx-decode   # stops a running decode; its file is queued again at gale-rx's next start
systemctl --user kill -s HUP gale-rx   # copy Gangleri's schedule now, then re-read it, slot-channels.txt and the park files
journalctl --user -u gale-rx           # events only: no slot, plan, channel or frequency
```

The unit is `~/.config/systemd/user/gale-rx.service`. It runs with `Restart=on-failure`,
`RestartSec=30` and `Nice=0`. Exit 2 is a refusal (port identity, card, setting), and
`RestartPreventExitStatus=2` stops it from restarting. After 5 starts in 10 minutes it stops for
good, until `systemctl --user reset-failed gale-rx`. This user unit is not enabled, so it does not
start at boot, and no installer enables it. The station's unit is the system unit of section 5a,
which `install_rx_root_gangleri.sh` enables.

## 5a. Gangleri: install, root steps and the safety checks

**The devices, by fixed name only.** The CAT port is `/dev/scu17-cat` (interface 00, by the
CP2105's serial, from gale-key's `99-greybeard-scu17-ports.rules`). The audio is ALSA card id
`CODEC` (`hw:CARD=CODEC,DEV=0`; by-id `usb-Burr-Brown_from_TI_USB_Audio_CODEC-00`, USB
08bb:29b3, read on Gangleri 2026-11-26). Never a `ttyUSB` number and never a card index: the
unit names them, and the install refuses anything else.

**Root steps** (`scripts/install_rx_root_gangleri.sh`, run as mint, each step by sudo; `--dry-run`
lists them):

1. `apt-get install -y python3-serial`, when python3 cannot import `serial`. gale-rx's native
   CAT backend needs pyserial, and Gangleri had none.
2. `groupadd --system scu17-audio`, when it is missing. Nobody is added to it: gale-rx's unit and
   gale-key's take it with `SupplementaryGroups=`.
3. `install -m 644 tools/udev/71-greybeard-scu17-audio.rules /etc/udev/rules.d/`. Gangleri's sound
   nodes are root:audio 0660 with a uaccess ACL for the seat user (gale-kiosk), and mint is not in
   `audio`. The rule takes the CODEC's nodes out of uaccess and makes them root:scu17-audio 0660.
   So gale-rx and gale-key reach the CODEC through their units' group, the kiosk's PipeWire and
   mint's desktop session cannot play into the radio's data jack, and mint's own groups do not
   change (that would need mint's user manager restarted, and the scanner with it). It must sort
   between `70-uaccess.rules` and `73-seat-late.rules`, hence `71-`.
4. The staged unit into `/etc/systemd/system/gale-rx.service`, after checking that it is gale-rx's,
   names no gale-ptt and has `SupplementaryGroups=scu17-audio`. It is a system unit with
   `User=mint`, because a user unit cannot take `SupplementaryGroups=`.
5. `udevadm control --reload`, and `systemctl daemon-reload` when step 4 ran. Never `udevadm
   trigger`. The audio rule takes effect at the next plug-in of the SCU-17. Then
   `systemctl enable gale-rx.service` (not `--now`), unless it is enabled already: gale-rx starts at
   the next boot, and gale-key (enabled by its own installer, with `After=gale-rx.service` and no
   `Wants=`) after it. Nothing is started by this step, and no approval is given (bench,
   `--confirm-ptt-line`, on-air stay as they are). Where the SCU-17 is absent the unit's preflight
   refuses with exit 2 and `RestartPreventExitStatus=2` keeps it down: no restart loop.
6. `tools/wireplumber/51-greybeard-scu17-off.lua` into `/etc/wireplumber/main.lua.d/` (every
   user) and into gale-kiosk's own `~/.config/wireplumber/main.lua.d/`. It disables the CODEC's ALSA
   device in PipeWire, matched by its device name and by its USB ids, so it is no session's sink
   or source, default or chosen. It also raises the internal card (HDA Intel PCH) so it is every
   session's default sink. **Nothing is muted**, anywhere (Alex): the route is taken away, and
   gale-rx's and gale-key's own access through `scu17-audio` stays at its normal level.
7. The CODEC's `/dev/snd` nodes as they are now, after checking the card `CODEC` is USB
   08bb:29b3: the seat's ACL removed, and root:scu17-audio 0660, as the 71- rule sets them at the
   next plug-in.
8. With `--restart-wireplumber` only: WirePlumber restarted for gale-kiosk and for mint, so each
   reads the rule and lets go of the CODEC. The kiosk's sound moves to the internal card. Without
   it, the rule takes effect at each session's next WirePlumber start.
9. The tables, root's and writable by no one else (`docs/services.md`, "Where the tables live";
   `docs/station-controller.md`, "The radio table"): every public table of `plans/services/` into
   `/etc/greybeard-ale/services/`, each restricted table from `--service-table FILE` only (the
   station build's own `<service>.json`, never a file of the checkout or one any git repository
   tracks, never made up), and
   `plans/radios.json` into `/etc/greybeard-ale/radios.json`. A public table and the radio table
   are `root:root` 0644. A restricted table is not for every local user: it is root's, 0640, and
   its group is the station user's own group. gale-rx, gale-key and the core run as the station
   user, so each reads it, and the kiosk user does not. The installer reads `User=`, `Group=`
   and `SupplementaryGroups=` of each of those three units that is installed, and refuses a
   restricted table that one of them could not read. Each table is checked by its own
   loader before anything is written. The check covers the tables this run writes and the
   installed tables it leaves in place, because every reader loads the whole directory. A table
   a loader refuses stops the install with the loader's reason, and nothing is written. No value
   is printed. A table it replaces is kept first in `/var/backups/greybeard-ale/tables-<UTC>-<pid>/`,
   for root alone (0600, in directories 0700).
   After writing, what is installed is compared with the checked copy. When that differs, or a
   write fails, the tables are put back from that backup, nothing is restarted and the run fails.
10. The programs that read the tables are restarted (gale-rx, gale-key, the core), each only
    when it is running now. Nothing is started. They go one at a time, by `systemctl
    try-restart`, in that order. gale-key asks systemd for the controller's control group when it
    starts (`docs/gale-tx.md`), so gale-rx is restarted first and must be active, within
    30 s, before gale-key's restart is asked. The core is last. After a failure the units not
    yet reached are left running as they are. At the end each is checked again, and gale-key
    is asked (`gale-key --status`) whether it found the controller's control group. The run
    exits non-zero and names the unit when a restart fails, a unit is not active, or gale-key
    says `controller_cgroup: unresolved` while gale-rx runs. Before any restart, while gale-rx
    and gale-key both run, a gale-key whose `--status` has no `controller_cgroup` (one installed
    before it) is refused with exit 2 and nothing restarted. The fix it names: install gale-key
    from this checkout first (`scripts/install_gale_key.sh`), then run this again.

    A table that was written is not in force until this step has succeeded: step 9 leaves a
    stamp, `/var/lib/greybeard-ale/tables-restart-pending`, before its first write, and only a
    step 10 that succeeded removes it. While the stamp is there, every run does this step,
    though it finds each table current. `--no-restart` skips the step and says `RESTART
    PENDING`. `--tables-only` runs steps 9 and 10 alone.

**Why** (Alex, 2026-11-26: "the default audio rout should change as this is a design flaw"). On
Gangleri the gale-kiosk seat's default sink was the SCU-17's CODEC, through the uaccess ACL on its
nodes. Anything the kiosk played went to the FT-897D's DATA jack, the transmitter's audio input.
Steps 3 and 6 to 8 end that, and the preflight's `codec_sessions` check (below) refuses a start
while it is not so.

ModemManager on Gangleri was masked by Tyr on 2026-11-26, before the SCU-17 was plugged in. The
ports rule is gale-key's and is installed with it.

**Order: gale-rx's root steps first, then gale-key's installer.** `install_rx_root_gangleri.sh`
creates the group `scu17-audio`, and gale-key's installer takes it: run
`scripts/install_gale_key.sh ... --audio-group scu17-audio --scu17-serial SERIAL` after it. That
installer writes the host file (`outbox`; no longer `channel-plan`) and renders the ports rule with the
serial match. gale-rx's preflight and its channel table read both, so gale-rx is started only
after gale-key is installed.

**Install** (as mint, no root, then the root steps above):
`scripts/install_rx_sched.sh --profile gangleri --scu17-serial SERIAL`.
`--scu17-serial` writes `scu17-serial` into the
private `gale-rx.conf`, which the preflight needs; the profile carries no serial, and with the
preflight on the install is refused until the file has one (issue 21). On a station that holds no
clone, the installer runs from the tree `scripts/deploy_gangleri.sh` ships, which has no `.git`:
it then installs from that tree as it is (or from `--source DIR`), modem included: the tree
carries `third_party/m110-modem`. `--modem-source DIR` builds another modem tree in its place, and
`--modem-commit` (a full 40-character SHA only) says which commit that tree is; with no
`--modem-source` it selects nothing. A plain tree cannot be hashed, so there `BUILD.json` records
this tree's commit as `DEPLOYED_COMMIT` states it, with `modem_source` `in-tree, tree`. `--fetch-modem`
is accepted and fetches nothing. A modem source without `test/rx/reencode_check.py` (the 110A
content check) fails the install before anything is built or installed. Both installers refuse to run as root or under sudo. The profile renders the unit with `GALE_RX_CAT_PORT=/dev/scu17-cat`,
`GALE_RX_AUDIO_CARD=CODEC`, `GALE_RX_TERMINAL=gangleri`, the local schedule
(`~/greybeard-ale/local`, read by file, never copied anywhere else), the decode limits (section
4a), `GALE_RX_CORE_PORT=4100`, and `GALE_RX_PREFLIGHT=yes`
(no `ExecStartPre=`: `gale_rx.py run` runs the preflight itself, in the main process), with `User=mint`, `SupplementaryGroups=scu17-audio` and mint's
`XDG_RUNTIME_DIR`, so the decode unit still starts in mint's user manager (`systemd-run --user`;
lingering is on). It is staged at `~/.local/share/greybeard-ale/rx-sched/gale-rx.service` for the
root steps to install. Start and stop it with `sudo systemctl start|stop gale-rx`.
It also writes a WirePlumber rule that disables USB audio 08bb:29b3, so mint's own PipeWire never
holds the CODEC. That takes effect at `systemctl --user restart wireplumber`. The build runs at
nice 19. `--render DIR` writes the unit and the WirePlumber rule into DIR and touches nothing else.
The private `gale-rx.conf` still needs `scu17-serial = SERIAL` (the SCU-17's own serial).

**The safety checks before a start** (`gale_rx.py preflight`, and `run` itself, first, when
`preflight = yes`; the unit sets it with `GALE_RX_PREFLIGHT=yes`, `scripts/install_rx_sched.sh`). It opens nothing, and its output names no device number.
It refuses (exit 2) unless all of these hold:

| Check | Passes when |
|---|---|
| `scu17` | the SCU-17 with the pinned serial is plugged in: sysfs shows both its ports |
| `modemmanager` | `systemctl is-enabled ModemManager` says masked or not installed, or udev marks every SCU-17 tty `ID_MM_DEVICE_IGNORE=1` (`tools/udev/99-greybeard-scu17.rules`) |
| `ptt` | this user can neither read nor write any SCU-17 interface-01 tty, nor `/dev/scu17-ptt` (`os.access`: mode, group and ACL) |
| `cat_port` | the CAT port gale-rx would open passes `check_cat_port`: interface 00 by sysfs, the pinned serial, never interface 01 |
| `groups` | this process holds no `gale-ptt` group (gale-key's unit takes it; gale-rx's never does) |
| `audio` | the capture node of card `CODEC` is readable by this process (the unit's scu17-audio group); the card's index is read from `/proc/asound/CODEC` and never reported |
| `codec_sessions` | no seat or session can reach the CODEC. Each of its nodes is root:scu17-audio 0660 with no ACL. The system-wide WirePlumber rule that disables it is installed. No session process gale-rx can see (wireplumber, pipewire, pipewire-pulse, pulseaudio, chromium, chrome, firefox) holds a node. gale-rx runs as mint and cannot read another user's `/proc/PID/fd`; the permissions and the missing ACL cover those users, since none of them can open a node. |
| `pyserial` | `import serial` works (native backend) |

A failed check fails the start with exit 2. The check runs in the unit's main process, so
`RestartPreventExitStatus=2` holds and systemd does not restart it (systemd.service(5): that
setting has no effect on `ExecStartPre=`). A crash (exit 1, or a signal) is still restarted, up to
5 starts in 10 minutes (`scripts/install_rx_sched.sh`, the unit text).
The radio stays unpowered until every check passes and the first-open check of section 3 is done
(on Gangleri: `python3 -I ~/.local/lib/greybeard-ale/rx-sched/gale_rx.py preflight`, then `check`).

**After the install, before the first start:**

- `preflight` and `check` print `ok` for every line, with `audio` `hw:CARD=CODEC,DEV=0`.
- `wpctl status`, as gale-kiosk and as mint, lists no USB Audio CODEC device, and its default sink
  (`*`) is the Built-in Audio (alsa_output.pci-0000_00_1f.3...). The rule matches the device
  name Tyr read as gale-kiosk (`alsa_card.usb-Burr-Brown_from_TI_USB_Audio_CODEC-00`) and the USB
  ids. Its effect on a live session was not checked here (read-only access to Gangleri).
- `fuser -v /dev/snd/*` shows nothing holding the CODEC.

**The tuner follows the radio.** gale-rx tells the tuner daemon itself, on its socket
(`tuner-socket`), with the tuned row's dial and antenna ports from its own channel table
(docs/station-controller.md, "The tuner"). What follows is the forward through the core, kept
for one release behind `tuner-via-core = yes` (default `no`).

**The forward through the core (core ask C; `tuner-via-core = yes`).** After each tune that set the radio and read it
back, for any service and for a send's tune too, gale-rx sends the message core `{"cmd": "tuner_channel", "channel": "<designator>"}`
on 127.0.0.1:`core-port` (4100), as phoenix_nest_mars `src/appliance-core/docs/api.md` ("Tuner",
at 18d33ed) gives the call. The designator is the plan channel's label (`hz:LABEL` in the `.plan`); a park is named by its own channel in the channel table.
The core looks up the frequency and the antenna ports in its own channel plan and takes no
frequency from a client. A channel with no label cannot be named: it is logged as `tuner-channel-skipped`
(`why_code` `no-designator`). A park that names no channel is not tuned, so nothing is sent. The call runs in a child
(`gale_rx.py tuner-channel`, the designator on its stdin), one at a time, and the latest tune's
channel replaces any still pending. The core forwards to the tuner daemon, which can take 30 s,
so the loop never waits on it. A core that is down, refuses, or does not answer within 40 s is
logged (`tuner-channel ok=False why_code=core-down|core-unreachable|<the core's code>`), and the
tune and the recording go on. The designator is never logged.

**The keyed guard** (Alex: "Keep the guard"). Before each tune, gale-rx sends `{"cmd":"status"}`
to gale-key's socket, `/run/gale-key/key.sock` (`gale-key-socket`). It defers the tune when the
answer says `"keyed": true` (log `tune-deferred`, "tune deferred: keyed"), and also on no
answer within 1 s, a missing socket or any error ("gale-key not answering"). It asks once per
tune. A tune deferred because gale-key said "keyed" is tried again at the next scheduled tune
point, when the schedule's target changes, and until then the radio stays where it was. A tune
deferred because gale-key did not answer (it is restarting, or not yet up) is asked again every
2 s (`GUARD_RETRY_S`), by the same one question, until gale-key answers: the park is not left
untuned after a restart in which gale-rx came up before gale-key (the deferral is logged once).
Until gale-key is installed and running, every tune is deferred. The station controller's claim is the arbiter between the
schedule and a send (`docs/station-controller.md`): while a claim holds the radio no schedule tune
moves it, and a tune deferred by a claim is applied as soon as the claim is released. The keyed
guard stays as a second gate until gale-key takes orders only from the controller.

**The control socket**, the station controller's (`docs/station-controller.md`, which gives every request): `/run/gale-rx/control.sock`.
Its directory comes from the system unit (`RuntimeDirectory=gale-rx`, 0700, owned by mint), and
the socket is 0600: mint, and root (gale-key), only. Requests are newline-terminated JSON. gale-key asks
`{"cmd":"radio"}` once before PTT on, which answers `{"ok":true,"dial_hz":<int>,"mode":"DIG"|"USB"|"LSB",
"radio","channel","service","claim"}` from a fresh CAT read within 1 s, or `{"ok":false,"error":...}`
(CAT not open or stopped, the read failed, or another mode). gale-rx keeps CAT open as before (Alex: PTT keys on the SCU-17's
Standard port, DTR). The dial is never logged.

**Both plans must agree.** A net channel is tuned only when the channel table (the core's channel plan) holds it,
under the same label, at the same frequency as the private net plan. Otherwise the slot parks,
with an unnamed `CHANNEL-REFUSED` line (`plan-mismatch`). tuner_channel goes out only after a
tune onto such an agreed channel.

**A crashed content check** leaves the message `not checked`, with `why` "check failed: ...",
and is counted: `m110a.checks_failed` in the results, and `checks_failed` on the `decode-ok` line.

**munin** gets overflow ALE decode only (`scripts/deploy_engine.sh`): no modem verdict, no
gale_rx.py, cat_guard.py or radio_mode.py, and no RX event writer there.

**0xBE is never sent.** On Gangleri the CAT port's ACL lets any of mint's processes write CAT.
Every frame gale-rx writes passes `cat_guard.check_frame` (`tools/cat_guard.py`, gale-key's, the
one source), which refuses 0xBE in any position. gale-rx has no 0xBE rule of its own. A packed BCD
frequency cannot hold 0xBE anyway (each nibble is 0 to 9). `install_rx_sched.sh` installs
`cat_guard.py` and `radio_mode.py` beside `gale_rx.py`.

**Native CAT only.** `cat-backend = hamlib` is refused (exit 2): Hamlib writes its own frames,
which cat_guard cannot see, and Hamlib's receive role sets no DIG. gale-key refuses it for the
same reason. `gale_cat.py` is no longer installed.

**Store.** Recordings land at `/srv/greybeard-store/greybeard-ale/gangleri/rx897/` (rec/ and
captures/); the folder is the radio table row's `recordings_dir` (`docs/station-controller.md`, "Each radio's recordings folder"), and the RX event lines at `.../gangleri/modem-rx/`, all MARS world. gale-rx writes
nothing under `amateur/`. The store-loss handling is section 7a's: local-first into the buffer, a
store probe every 60 s in a child under a 10 s timeout, nothing written while the store is not a
read-write mount holding `greybeard-ale/gangleri`, and a mover that lands only verified sets.
The scanner falls back to `local/` and holds off the store for an hour after a failure. gale-rx's
buffer does the same job without the hold: the recorder never touches the store, so a flapping
store costs it nothing.

## 6. Private files (`~/.local/share/greybeard-ale/private/rx-sched/`, mode 700)

| File | Holds |
|---|---|
| `gale-rx.conf` | settings, `key = value` (section 7); `scu17-serial` is required |
| `schedule` → `schedule.d/<UTC>.<pid>/` | the copy: `net_schedule.txt`, `net_plans/*.plan` (CUI) |
| `park.txt` | the park frequency and mode (CUI) |
| `slot-channels.txt` | per-slot channel overrides |
| `rec/YYYY-MM-DD/` | the buffer (`buffer-dir`): every recording, recorded and decoded here, until the mover lands it on the store (section 7a) |
| `modem-rx/` | the RX event log's fallback (`events-fallback`) while the store is not usable |
| `decoding.json` | the recording a decoder holds, while it holds `decode.lock` |
| `gale-rx.log` | JSON lines with the detail; never a frequency |
| `controller-sends.jsonl` | the station controller's accepted sends, by WAV path, until each is ordered or refused |

Only `park.txt`, `slot-channels.txt` and the schedule copy hold frequencies.
Nothing here enters a repo, a log excerpt or a message.

## 7. Settings (`gale-rx.conf`)

| Setting | Default | |
|---|---|---|
| `scu17-serial` | none: **required** | the SCU-17's USB serial number |
| `cat-port` | the by-id link `...CP2105_<serial>-if00-port0` | `/dev/scu17-cat` on Gangleri (set by the unit) |
| `cat-baud` | 4800, and nothing else is accepted | menu 019 [OM] p.54 (PDF 56), p.57 (PDF 59) |
| `audio-card` | `CODEC` | by name, never an index; on Gangleri the card id the udev rule sets (section 5a), set by the unit |
| `channels` | 1 | 2 for stereo |
| `schedule-host`, `schedule-path`, `schedule-refresh-h` | `gangleri`, `greybeard-ale/local`, 6 | `schedule-host = local` copies the same files by file, not scp, from `schedule-path` (absolute, or under the home directory): gale-rx on Gangleri |
| `min-free-gb`, `disk-check-s`, `health-every-s` | 10, 60, 3600 | |
| `decode`, `m110a-offsets`, `m110a-max-message-s` | yes, `0,-50,50,-100,100`, 300 | `decode = no` decodes nothing, not even the recordings queued at start |
| `recorded-decode-worker`, `recorded-decode-services` | `no`, empty | `yes` hands the settled recordings of the services whose table says `overflow_engine: true`, and of the services named in `recorded-decode-services` (names, space or comma separated), to the recording worker (`tools/recorded_decode.py`). Requires the RX event writer. The example station maps set neither; a service whose table keeps its scan windows local goes only when named here. |
| `ale-offsets-net`, `ale-offsets-park`, `backlog-h` | empty (ale-rx's own), `0`, 12 | |
| `decode-unit` | `gale-rx-decode` | the decoder's own user unit (section 4); `none` runs it as gale-rx's child |
| `mover-unit` | `yes` | the mover in its own user unit, `gale-rx-mover` (section 7a); `no` runs it as gale-rx's child, in the live unit's cgroup. A host setting: `GALE_RX_MOVER_UNIT` in the unit wins. Ignored under `GALE_RX_BACKGROUND_UNITS=yes` |
| `decode-memory-high`, `decode-memory-max` | `4G`, `6G` | the decode unit's `MemoryHigh` and `MemoryMax` (section 4): a whole number with an optional `K`, `M`, `G` or `T` (1024-based, as systemd reads them), each at least 1G, high no more than max; anything else makes `run` refuse to start (exit 2) |
| `modem-commit` | none | read by the install script only with `--modem-source`, as that tree's commit; `--modem-commit` wins |
| `host-conf` | `/etc/greybeard-ale/gale-key.conf` | gale-key's host file: `outbox` and `station-dir` (the station controller), and from an older install `channel-plan`, the core's plan file the one-release fallback reads when there is no channel table of record (docs/station-controller.md, "Stage 1 compatibility") |
| `services-dir`, `radio-table` | the loader's default (`/etc/greybeard-ale/services`), `/etc/greybeard-ale/radios.json` | the service tables and the radio table (`docs/station-controller.md`), read once at start, root-owned |
| `claim-max-s`, `send-wait-s` | 120, 60 | the longest claim on a radio (at most gale-key's 120 s cap) and the longest a standing send waits for one |
| `bin-dir`, `work-dir` | `~/.local/lib/greybeard-ale/rx-sched/bin`, see section 4 | |
| `rx-status-every-s`, `cat-retry-s` | 60, 30 | |
| `frontend-set` | `yes` | `yes`: after the first CAT open gale-rx sets the radio's front end (IPO, ATT, NB, AGC on) by the EEPROM write, and tries again every 60 s until it holds (`tools/frontend_set.py`, issue #116; `docs/yaesu-cat-undocumented.md`, "Setting the front end"). `no` only for the unit tests |
| `store` | `/srv/greybeard-store` | the data store's mount point (section 7a); absolute, not `/` |
| `terminal` | empty: this host's short name | the store's `greybeard-ale/<terminal>/` folder |
| `unit-spool` | empty: `PRIVATE/unit-tx` | where the controller writes a radio head's bursts for draws-send (0700). On Har the map's key line sets the RAM outbox's `/run/greybeard/tx/unit-tx` (issue #98; `docs/gale-tx.md`, "Outgoing audio in RAM"). Outgoing audio only: recordings never go there |
| `buffer-dir` | empty: `PRIVATE/rec` | where every recording is written and decoded before the mover lands it on the store; absolute, never inside the store or holding it. One gale-rx did not make is never chmod'ed |
| `store-check-s` | 60 | how often gale-rx asks whether the store is usable, and moves the buffer when it is |
| `events` | `yes` | `no` writes no RX event line |
| `events-fallback` | empty: `PRIVATE/modem-rx` | the event log's fallback (`tools/rx_events.py`); absolute, never inside the store or holding it |
| `decode-cpu-quota` | empty: none | the decode unit's `CPUQuota` (section 4a), e.g. `150%` |
| `defer-load`, `defer-lag-s`, `scanner-lag-file`, `defer-check-s` | off, off, none, 60 | decode defer (section 4a) |
| `core-port` | empty: none | the message core's API port; with `tuner-via-core = yes`, after each tune, `tuner_channel {channel}` (section 5a) |
| `tuner-socket` | `$XDG_RUNTIME_DIR/ldg-tuner/control.sock` | the LDG tuner daemon's socket: after each tune, `tuner_channel {freq_hz, ant_rx, ant_tx}` from the channel table (docs/station-controller.md, "The tuner"); none there: nothing sent |
| `tuner-via-core` | `no` | `yes`: tell the tuner through the core's `tuner_channel` instead, as stage 1 did (one release) |
| `preflight` | `no` | `yes`: `run` refuses to start unless `gale_rx.py preflight` passes (section 5a) |

**The unit's own settings win.** The unit `install_rx_sched.sh` writes can carry `Environment=`
lines (`GALE_RX_CAT_PORT`, `GALE_RX_AUDIO_CARD`, `GALE_RX_TERMINAL`, `GALE_RX_SCHEDULE_HOST`,
`GALE_RX_SCHEDULE_PATH`, `GALE_RX_DECODE_CPU_QUOTA`, `GALE_RX_DEFER_LOAD`, `GALE_RX_DEFER_LAG_S`,
`GALE_RX_SCANNER_LAG_FILE`, `GALE_RX_PREFLIGHT`, `GALE_RX_CORE_PORT`; `HOST_ENV` in the source). Each one present overrides the same setting
in `gale-rx.conf`, and gale-rx passes them to the decode unit. So the device names are the ones the
install rendered, whatever the private conf says.

A `terminal` that is not a host name (letters, digits, `_ . -`), a `store-check-s` that is not a
finite number over 0, a `store`, `buffer-dir` or `events-fallback` that breaks the rules above, or
an `events` other than `yes` or `no`, or a decode limit outside the rules in section 4a, makes
`run` refuse to start (exit 2). `flush-buffer` refuses
the same store settings.

## 7a. The data store, CAPTURE.modems.json and the RX event log

**Local first.** gale-rx always records into its buffer on this host (`buffer-dir`, default
`PRIVATE/rec/YYYY-MM-DD/`): the open recording, its sidecar, its results and its payloads. The
decode runs on that buffered copy. Once a recording is closed, decoded and settled, the mover
lands it on the data store, at `STORE/greybeard-ale/TERMINAL/RADIODIR/rec/YYYY-MM-DD/`, and
publishes its `CAPTURE.modems.json` to `STORE/greybeard-ale/TERMINAL/RADIODIR/captures/`, with the
payload files it lists beside it. `RADIODIR` is the `recordings_dir` of the radio table's row for the radio the
schedule drives (`rx897` on Gangleri, `rx857draws` on Har; `docs/station-controller.md`, "Each radio's recordings folder"). A recording sits on this host only until then, normally a few
minutes after its segment closes. The recorder's loop never touches the store's path: not its
mount, its folders or its files. A store that stalls therefore never holds up the capture.

With `recorded-decode-worker = yes`, a service with `receive.overflow_engine = true`, or named in `recorded-decode-services`, sends a
closed, settled FLAC and sidecar to the store before decoding. The mover puts the verified
source digest in `decode_pending`. The capture listing records completion. A stopped worker
leaves the recording queued on the store. The live controller continues to process bursts.

`STORE` is `store` and `TERMINAL` is `terminal` (section 7). On the store, every folder from
`RADIODIR` down is mode 700 and every file mode 600, owned by the user gale-rx runs as. The
buffer's day folders are 700 and its files 600.

### Private burst metadata

Each terminal owns one private database at
`/srv/greybeard-store/greybeard-ale/TERMINAL/burst-meta.sqlite` (0600).
Only the terminal's own processes should open it. SQLite WAL requires shared
memory and locking on the same host. Do not open it over another host's store
mount or copy a running database file. Keep exports as private as recordings.
No metadata is added to the tracked mode table.

The controller queues observations for payload, ARQ, ALE and RLSU transmissions
and live decoders. A background worker saves pending observations under
`PRIVATE/burst-pending/`. Another worker checks the recorder's store guard,
commits each insert and retires its local transport copy. It retries pending
files after an outage or restart. The database has a `schema_version` row (1)
and a `bursts` table. Triggers refuse updates and ordinary deletes. A repeated
insert with a retained ID leaves the first observation intact.

Each terminal stores its own size limit in the single `burst_retention` row
in `burst-meta.sqlite`. The default is 2 GB (2,000,000,000 bytes). To set
a 500 MB limit on the owning terminal, run this SQL in that database after
the first writer has initialized it.

```sql
UPDATE burst_retention SET limit_bytes = 500000000 WHERE singleton = 1;
```

Live capture and backfill check the limit after each append. If the page count
times page size plus WAL bytes could exceed the limit, the writer runs a
truncating checkpoint and checks again. A busy checkpoint defers enforcement
until the next append. The writer reclaims free pages with incremental vacuum,
then removes bursts in ascending UTC order (ID breaks ties) only while more
space is needed. The delete trigger permits only the selected ID on the pruning
connection during its delete. After commit the writer logs one
`burst-meta-prune` line with the count and first and last removed UTC times,
then checkpoints again. A concurrent reader can delay WAL truncation.
Allow room for the empty schema or all observations may be removed.
Existing databases need a one-time SQLite VACUUM on first writable open to
enable incremental vacuum. Allow temporary disk space for the rebuild.
Pruning never opens recordings or sidecars.

Join observations by UTC and mode. The recording reference is relative to the
terminal folder and identifies the segment at onset. TX uses PTT time when
available and otherwise order time. ALC, PO and SWR are median keyed CAT meter
codes (0–15). Drive is the peak in dBFS of the transmitted audio. Duration uses
gale-key's keyed seconds or the radio head's PTT edges. RX uses modem sample
times and measurements where available. The recorder retains 180 seconds of
audio in memory for delayed reports. Audio estimates use RMS level in dBFS,
the median power of up to two preceding seconds for the floor, and signal power
after subtracting noise for SNR. A decode indicates modem success, independent
of subsequent forwarding. Multiple decoders can observe one transmission.
A missing reading is NULL with an explanation in `reasons`. A burst that
produces no live report may still be identifiable in the recording.

Run the following commands on the owning terminal using its configured store,
terminal name and radio table. Export creates a **new** JSONL file covering
the half-open UTC interval. Use that copy for analysis on a dev or analysis host.

```sh
nice -n 15 ionice -c 3 python3 -I tools/burst_meta_backfill.py \
  --store "$STORE" --terminal "$TERMINAL" --radio-table "$RADIO_TABLE" \
  export 2026-12-14T00:00:00Z 2026-12-15T00:00:00Z "$TMPDIR/bursts.jsonl"
nice -n 15 ionice -c 3 python3 -I tools/burst_meta_backfill.py \
  --store "$STORE" --terminal "$TERMINAL" --radio-table "$RADIO_TABLE" \
  backfill 2026-12-14 --results "$RUN/payload-air.json"
```

Backfill reads closed FLAC or WAV recordings in place under the UTC date folder,
their sidecars, and matching `.results.json` or `.modems.json` reports. Optional
repeatable `--results` accepts payload-air results matched by DEC digest, or
JSON arrays, JSON objects with `bursts`, and JSONL burst events with `utc` or
`carrier_sample_utc`, mode, service and decoded status. Untimed steps alone
cannot establish burst times. For unmatched audio, 50 ms windows at least
6 dB over the recording's 20th percentile for at least 200 ms identify
candidates. Interference can also meet this threshold. Without a matching
verdict the decode is unknown. Backfill rows use `source=backfill` and NULL
TX fields with reason "not recorded at the time". Reruns deduplicate by
recording, UTC and mode while those rows are retained. Recordings stay intact.

### Store availability

**When the store is usable.** Only while all of these hold (`probe_store`):

- it is a mount point and not mounted read-only: the test `tools/rx_events.py` (`store_usable`)
  and the scanner launcher use;
- its `greybeard-ale/TERMINAL` folder is there, on the store's own file system. gale-rx never
  makes a folder above `RADIODIR`, so an empty mount point is never written;
- it has at least `min-free-gb` free. A full store counts as unusable, and recordings wait in the
  buffer. The recorder pauses only when the buffer is below `min-free-gb`
  (`DISK-LOW-RECORDING-PAUSED`), because the buffer is where every recording is written.

gale-rx asks in a child (`gale_rx.py store-probe`) once at start and then every
`store-check-s`, also while the mover runs. The loop reads only the last answer. A probe that has
not answered within 10 s (`PROBE_TIMEOUT_S`) is sent TERM, and the store counts as not answering.
No new probe starts while that one still runs, and the probe is reaped once it ends. A change is
logged once: `store-usable`, or `STORE-UNUSABLE` with why.

**A network store must be soft-mounted with a timeout** (NFS `soft,timeo=`; CIFS `soft`). The
mover and the probe are children and can be left behind, but a hard mount that stops answering
leaves them in uninterruptible sleep until it comes back. On a network store, the read-back after
each copy (below) checks the client's cache, not the server's disk.

**The store's file system, by st_dev.** The store's root has an st_dev when the probe finds it
usable. The mover takes it as its pin. Every folder it makes or uses on the store, and every file
it writes there, must carry that st_dev: the day folder, a moved file, `captures/`, the payloads
and the listing. A store unmounted under the mover leaves its mount point on the root file
system, with a different st_dev. A write there is refused (`StoreGone`), never verified. Every
folder the mover makes on the store is at or below `RADIODIR`.

**The mover.** When the store is usable and the buffer holds recordings, gale-rx runs
`gale_rx.py flush-buffer` at nice 19 and I/O class idle. One mover runs at a time (`flush.lock`).

- **The mover runs in its own user unit** (issue #14), `gale-rx-mover.service`, started with
  `systemd-run --user --pipe --wait` and `Nice=19`, `IOSchedulingClass=idle` and `CPUQuota=50%`.
  It sits outside gale-rx's cgroup, so a mover run never spends a CPUQuota set on the live unit
  (`--unit-cpu-quota`), and its I/O and CPU do not count against the live receiver's. systemd-run
  stays gale-rx's child: the worker reports its PID and CPU time on the pipe, so the key hold below
  stops and continues the worker itself. This is the default (`mover-unit = yes`).
- **Fallbacks.** Without systemd-run, the mover runs as gale-rx's child (`mover-unit-unavailable`).
  When systemd-run exits before the worker reports (no user manager, say), gale-rx logs
  `mover-unit-failed` and runs the mover as its child for `UNIT_RETRY_S` (300 s), then tries the
  unit again. Under `GALE_RX_BACKGROUND_UNITS=yes` there is no fallback: the run is deferred
  (`buffer-flush-deferred`).
- **The opt-out**, `mover-unit = no` in `gale-rx.conf` or `Environment=GALE_RX_MOVER_UNIT=no` in the
  unit, runs the mover as gale-rx's child, inside the live unit's cgroup, as before issue #14. Use it
  only on a host where gale-rx cannot reach a systemd user manager and the fallback's log lines are
  unwanted. The station units ignore it. When the probe then finds the store unusable, gale-rx sends the mover TERM
and reaps it. That is safe at any point: nothing in the buffer is unlinked before its whole set is
verified on the store.

**The mover never lands on a key** (issue #98). On 2026-12-02 one ALE answer on Gangleri took 472 ms
from its order to KEY-UP inside gale-key, against 231-278 ms for 39 of 41 answers. The mover was running
during both slow answers that day. So the mover waits while a frame is ordered or keyed:

- **Busy.** A frame is ordered or keyed while any claim on any radio is keyed, from the order (`key_on`) to
  the key's end, or holds an ARQ frame for the PTT owner (`arq_held`).
- **Paused at the order.** A running mover is stopped (SIGSTOP) as the order is made, before it reaches
  gale-key or the Pi, and continued (SIGCONT) on the first pass after the frame is over
  (`buffer-flush-paused`, `buffer-flush-resumed` with the seconds held).
- **Held at the start.** A mover due at a store check while a frame is busy is not started
  (`buffer-flush-deferred`). It starts on the first pass after the frame is over, without waiting for the next
  store check.
- **The bound.** One mover run is held for at most `MOVER_HOLD_MAX_S`, 180 s in all, counting its held start
  and its pauses.
  Past the bound the run goes on unheld to its end (`buffer-flush-hold-bound`), and the next
  run is held again. A busy radio never keeps the buffer from draining for long.
- **A stopped mover still ends.** When the store goes unusable while the mover is stopped, it is sent TERM and
  then continued, so it takes the TERM. When gale-rx stops, a stopped mover is continued and left to finish.
  Left stopped, it would hold `flush.lock`, and every later mover would give up (`buffer-flush-busy`).
- **What it does not stop.** The kernel still writes back pages the mover has already written, and finishes
  an fsync it is in, after the SIGSTOP. `copy_verified` fsyncs each file once, after its last chunk, so that tail
  is at most the file being copied (an hour's FLAC is about 100 MB) and the fsync under way.

Each recording moves as a whole set: the FLAC, sidecar, results, ALE words and payloads.

- **Which sets.** A set moves when all of these hold:
  - its sidecar says `"closed": true`;
  - its FLAC was last written over 5 minutes ago (`FLUSH_SETTLE_S`);
  - it has results that do not wait for the gap re-decode (section 4). With `decode = no`, or
    once its FLAC is 3 days old (`STALE_UNDECODED_S`, past the start-up requeue), a set moves
    without results, so a decode that gave up never strands audio;
  - it is not the open recording, a queued one, or the one gale-rx is decoding;
  - it is not the one a decoder holds. The decoder writes `PRIVATE/decoding.json` while it holds
    `decode.lock`, so only that set waits and back-to-back decodes never starve the mover. With
    the lock held and that file unreadable, every set waits.
- **Leftovers.** A recording left open is a crash, a power loss, SIGKILL or a failed close. At
  gale-rx's next start it is decoded with `--recover` and then closed with
  `"closed_by": "recovered"`. One that already has results, or will not be decoded (`decode =
  no`, or older than the requeue reaches), is closed at start the same way. The mover then
  takes it.
- **Copy and verify.** Every file of the set is copied to the store into a hidden temporary file,
  fsynced, read back, and its sha256 compared with the buffered file's. It is then renamed into
  place. A file already on the store with the same sha256 counts as copied. When any file fails,
  or another file of that name is on the store, the copies this pass made are removed and the
  whole set stays in the buffer (`buffer-set-kept`).
- **Unlink.** Before anything in the buffer is unlinked, the store is checked again and every copy
  must be found on the pinned st_dev. Then the buffered copies are unlinked: a real unlink, never
  a trash, the FLAC last. A mover stopped between two unlinks leaves part of a set in the buffer,
  every file of it verified on the store. The next pass finds them all on the store with the same
  sha256 and unlinks the rest.
- **Same file.** A set whose store copy is the buffered file itself is refused, because unlinking
  it would remove the only copy. `run` and `flush-buffer` also refuse a `buffer-dir` or
  `events-fallback` inside the store or holding it.
- **Temporaries.** A temporary file (`NAME.tmpPID`, `.NAME.tmpPID`) is never part of a set. The
  mover removes temporaries over an hour old that no process holds open, in each buffer day
  folder, each store day folder it writes and `captures/` (`store-tmp-swept`, a count).
- **Day folders.** An emptied buffer day folder is removed, except today's and the open
  recording's.
- **Log.** The log has one `buffer-copy-verified` line per file (size and sha256 prefix), one
  `buffer-set-moved` line per set and one `buffer-flush-done` line per pass, with what it left
  and why. It never names a file. gale-rx's `buffer-flush-ended` line carries `held_s` when the run was held
  for a key.

**CAPTURE.modems.json.** It is written in the format `tools/modem_verdict.py` writes for the
RSP2's captures, which the core reads (phoenix_nest_mars `src/appliance-core/src/greybeard_modem.cpp`).
The mover publishes it from the store copy right after the set moves, on the pinned st_dev. Every
later pass retries any store set of the last 7 days (`PUBLISH_RETRY_DAYS`) that has results and no
listing yet. A late listing is fine: the core dedups bytes by sha256 and marks every decode
UNVERIFIED. `CAPTURE` is the recording's name.

- At the top: `capture` (the FLAC's name), `source` (the name of the radio table's row for the radio the schedule drives; `ft897` with no radio table), and `stream` headed by it, `recording` (its path under
  `rx897/`), `recorded_utc` (the recording's UTC start), `stream`, `seconds`, `programs` and
  `decoded_utc`.
- A recording published again gets a fresh listing, `CAPTURE.rN.modems.json`, with its payloads
  named `CAPTURE.rN.KIND.N.bin`. The core reads each name ending `.modems.json` once, so it picks
  up the new payloads. The earlier listing and its payloads are left as they are.
- `verdicts` holds one entry per burst found: 110A, then 110D, then Appendix C. Each entry has
  `waveform`, `mode`, `start_s`, `end_s`, `quality_db`, `eom`, `bytes`, `success`, `result` and
  `why`.
- Each entry has `"content": {"verdict", "why"}`. `verdict` is the burst's result word from
  `tools/content_check.py` (`RESULTS`, `burst_result`): `real`, `UNVERIFIED`, `content wrong` or
  `no decode`.
- A decoded burst lists `payload_file`, `payload_bytes`, its full `sha256` and `payload_kind`.
  The file is a sha256-verified copy beside the listing. A 110A burst in a Harris voice mode is
  `harris stream`, which the core skips.
- **Wrong decodes are marked, never sent on.** A `content wrong` burst keeps its verdict, but its
  payload is not listed, because the core hands on every payload file it finds listed. The
  payload stays beside the recording in `rec/`, and the entry says so under `withheld`.
- No carrier offset is written to it.
- The payloads are written first and the listing last, each by a hidden temporary file, fsynced,
  then renamed.

**The RX event log.** `tools/rx_events.py` (`docs/rx-events.md`) writes the lines, to
`STORE/greybeard-ale/TERMINAL/modem-rx/` or to `events-fallback`. gale-rx gives it the store only
while gale-rx's own probe finds the store usable, its TERMINAL folder included. Otherwise it gets
the fallback, so it never makes a folder on a store gale-rx would not write. The recorder's lines
(`follow`, `lost`) are written by a child (`gale_rx.py emit-event`), so the loop never waits on
the store. The decoder writes its own lines after probing the store itself. `stream` is
`HEAD:PLAN:INDEX` for a net, by its plan label and channel index, and `HEAD:park` otherwise. HEAD is the name of the radio table's row for the radio the schedule drives (the same row `source` names in the listing), so the 857Draws unit's streams are `draws857:...` and the FT-897D's `ft897d:...`; with no radio table, the legacy head `ft897`. The core keys `receivers[]` by radio and lists a radio's `streams` from its listings' heads, so recordings written under an older head (`ft897`) stay with the same radio: its `rx_log` lines carry `radio` and `radio_stream` under the radio's name either way.

- `follow` (src `live`): gale-rx has tuned onto a net slot's target, read it back, and records it.
  Written once per slot, and again after a `lost`.
- `lost` (src `live`): the recording of a followed net stopped unexpectedly. Causes: arecord
  ended, a write failed, the disk ran low, or CAT failed and stopped. A net recording whose
  decode fails gets one too, with its `ref`. A slot that ends as planned is not lost.
- For each burst of a decoded recording (src `recording`), as `modem_verdict` writes for capture
  bursts: a `failed` line (`no decode`), or a `decoded` line, and for 110A (110D and Appendix C:
  where the check ran) a `decoded` line (`UNVERIFIED`, before the check) then a `checked` line with
  the content check's result. A
  withheld burst's lines carry no sha256.
  `ref` is the recording's UTC start, its `-N` when two recordings started in the same second,
  and the burst: `20261123T010100Z#110A.1`. It never holds a file name. `decoder` is
  `m110a_rx@MODEM`, `m110d_rx@MODEM` or `appc_rx@REPO`, from `BUILD.json`, else `@unknown`.
- A re-decode (the Appendix C gap re-decode, section 4) writes its bursts' lines again.
- A failed event write is logged (`rx-event-not-written`) and never fails a decode or the
  recorder.

## 8. Archive to uror (retired 2026-11-29, Data link)

**Retired 2026-11-29.** Alex ruled on 2026-11-29 that uror is not used by stations: each terminal
holds its own data store (`/srv/greybeard-store`, CLAUDE.md "Hosts and recordings"). saga's
`gale-archive.timer` was stopped and disabled the same day. Then `tools/archive_to_uror.py`, its
tests (`tests/test_archive_rx.py`, and the archive's cases in `tests/test_archive_repair.py`) and
its unit files were removed (#13). Nothing a station or munin runs used it. munin's overflow
captures come back to the station's store over the engine link (`--return-files`,
`docs/decode-routing.md`). `tools/repair_captures.py` stays, with its tests in
`tests/test_repair_captures.py`, because the station image runs it
(`gale-repair-captures.service`). The installer's other job, saga's dev gale-tx and modem build,
is now `scripts/install_dev_modem.sh`. The text below is kept as it was, for the records already
on uror.

`tools/archive_to_uror.py` ran on saga from the `gale-archive` user timer
(`scripts/install_archive_timer.sh`). It reached munin over ssh and uror over SMB. On each run:

| What | Taken when | On uror | On munin after |
|---|---|---|---|
| an ale-engine capture: `CAPTURE.wav`, `CAPTURE.json` and every `CAPTURE.*` sidecar (the verdict hook's `CAPTURE.m110a.json`, `CAPTURE.modems.json`, `CAPTURE.m110a.N.bin`, `CAPTURE.m110d.N.bin`) | `CAPTURE.json` exists (closed), every file of the set is at least 10 minutes old, and no process on munin names `CAPTURE.wav` (the `--on-capture` hook still running on it) | `greybeard-ale/munin/captures/`, flat, under the same name as on munin; the archive's own 110A check beside it as `CAPTURE.archive.m110a.json` | the whole set is deleted, `.wav` first, once the NAS listing shows every file at full size |
| an orphan capture sidecar: a `CAPTURE.*` file named like a capture (`YYYYMMDDTHHMMSSZ_...`) with no `CAPTURE.wav` beside it (not even a symlink) | at least 30 minutes old | `greybeard-ale/munin/captures/`, beside the pair it belonged to | deleted once the NAS listing shows it at full size |

**Capture sidecars.** munin's `ale-engine --on-capture` hook (`tools/modem_verdict.py`) writes
its verdict files beside each capture as it closes, and can still be writing them after the pair
is 10 minutes old. The pair waits while the hook runs, because the hook is started with the
capture's path and the archive holds any capture that a process names. A sidecar that arrives after its pair has left
goes on its own once 30 minutes old, to the same `captures/` folder on uror. Captures have no
day folder on munin or on uror. A capture with no `CAPTURE.json` is open, or was left unclosed
by an engine stop: its sidecars stay, and `repair_captures.py` closes an unclosed one first, as
before, after which it goes as a pair. The repair touches only a regular `.wav`: it never follows
or writes through a symlink (a symlinked `.wav`, live or dangling, is counted as skipped), ignores
a name starting with `.`, and reports a file it cannot repair and carries on, so one bad entry
never stops the archive run. Only regular files with plain names are taken, never a
symlink. A name starting with `.` (the hook's temporary file) and a file not named like a
capture are never taken.

**Two 110A results.** munin's hook writes `CAPTURE.m110a.json` from `m110a_check.py`, using the
carrier offset that ALE measured. The archive runs the same check on saga with offset 0, and
there the MELPe coder adds voice audio. Both are kept. munin's file keeps its own name on uror,
whether it comes with the pair or later as an orphan. The archive's file is
`CAPTURE.archive.m110a.json` (`ARCHIVE_M110A`). The archive runs the check in a scratch folder,
so it never overwrites a file pulled from munin. Any other file the check writes is added only
when munin sent no file of that name.

**FT-897D audio is never carried.** The archive does not list, copy or delete anything in the
private store: not gale-rx's recordings (the buffer), and not the net-rx recordings. gale-rx
writes its recordings to the data store and moves its own buffer there (section 7a).

The archive never reads the private store, so it never takes `gale-rx.conf`, `gale-rx.log`,
the schedule copy and plans, `park.txt`, `park.override`, `slot-channels.txt`, the SDRplay
installer or `SHA256SUMS`.

Every line the archive prints, on every path, gives counts and sizes only, never a file name.
That covers the captures it repairs and checks for 110A: it prints only the counts from
`repair_captures.py` (captures repaired, then symlinks skipped and files failed) and
`m110a_check.py`, not their per-file lines or error text. A failed
command is reported by its name and exit status, without its stderr. Any other failure is
reported by its exception type alone. `--dry-run` reports what would move and changes nothing.

## Not established

- Whether the radio drops a partial CAT block after the 200 ms gap [OM] p.64 (PDF 66) does not say.
- What bit 7 of the read mode byte means, and the acknowledgement byte's value. Neither is in the
  manual. gale-rx needs neither: it masks the bit and does not read the byte's value.
- Whether the RTS/DTR pulse at open does anything through the CT-62. Section 3 watches for it.
- Whether I/O class idle (`IOSchedulingClass=idle`, `ionice -c3`) puts the decoder's I/O behind the
  recorder's. The private store is on `sda`, whose scheduler is mq-deadline (**measured**,
  `/sys/block/sda/queue/scheduler`). How mq-deadline treats the idle class was not checked. BFQ is
  the scheduler that is documented to honour it.
- Whether a FLAC recording cut short by a crash is complete. libsndfile is synced every 30 s, so
  at most the last 30 s are at risk. A sidecar left with `closed: false` is queued for decode at
  the next start. Its results carry a note that it was not closed cleanly.

## References

[1] Yaesu Musen Co., Ltd., *FT-897D Operating Manual*, EH012M105. [Online]. Available: https://www.yaesu.com/Files/4CB893D7-1018-01AF-FA97E9E9AD48B50C/FT-897D_OM_ENG_EH012M105.pdf

[2] Yaesu Musen Co., Ltd., *SCU-17 USB Interface Unit Instruction Manual*, EAK21X701. [Online]. Available: https://www.yaesu.com/Files/4CB893D7-1018-01AF-FA97E9E9AD48B50C/SCU-17_OM_ENG_JPN_EAK21X701.pdf

[3] Yaesu Musen Co., Ltd., *Virtual COM Port Driver Installation Manual* (FT-897D / SCU-17), 1909-C. [Online]. Available: https://www.yaesu.com/Files/BB2B47AE-1018-01AF-FAE48FDCB1919193/USB_Driver_Installation_Manual_ENG_1909-C.pdf

[4] The Hamlib developers, *Hamlib*, `rigs/yaesu/ft897.c` (`ft897_send_cmd`, `ft897_send_icmd`, `ft897_get_mode`) and `rigs/yaesu/ft817.c` (`ft817_read_ack`), LGPL-2.1. [Online]. Available: https://github.com/Hamlib/Hamlib
