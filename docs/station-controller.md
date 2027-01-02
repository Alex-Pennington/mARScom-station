# The station controller: the link controller for the station's radios

gale-rx (`tools/gale_rx.py`) is the one master controller of the station's radios. This is
decisions D2 and D9 of roadmap greybeard-ale #18 [1]. It does for the station what the
Communications Processor did behind Message Machine's streams. It drives the FT-897D by CAT, and
the RSP2 through the RSP2's driver, the scanner, which takes its orders from it (stage 2).

## Two controllers, and the layers

The topology is that of MIL-STD-188-141B Appendix D, figure D-1 [4]. User traffic goes to a
networking controller, which uses one or more link controllers, which use the radios.

- **The networking controller** is the core's Network layer (HFNC, [4, D.4.2]). It owns the
  address list and the routing table, and it decides where traffic goes: which network
  (service), which destination, which link controller.
- **The link controller** is this controller. It owns the station's radios and decides how and
  when:
  - **Data link:** channel selection, because channel numbers are the link controller's alone
    [4, D.4.2.8.2]; the channel table; the radio table; access to each radio (the claim,
    priority, the receive schedule); the station ID; and whether the service's table allows the
    key.
  - **Physical:** setting the dial and mode by CAT, and reading them back. Only the controller
    writes CAT.
- **gale-key** is Physical only: the PTT gate under the link controller.
- **The service tables** are Network management, the station's data fill [3].

A program talks only to the layer next to it. The core never talks to gale-key and never reaches
CAT or PTT. The controller orders gale-key, it tells the tuner daemon the channel, and around
every key it has the daemon select the transmit port and go back (all Physical; "The tuner").

**All digital traffic is upper sideband** (Alex, 2026-11-26, #18). Mode is part of each channel's
setup: the controller sets DIG by CAT on every tune and reads the mode back. The radio's DIG MODE
menu (USER-U) is the operator's setting on the panel. No program writes it, and nothing confirms
it. There is no sideband setting, no sideband column and no sideband refusal.

**The controller's settings** are in `gale-rx.conf`, its host file:

- `claim-max-s` = 120 for the initial reservation. A claim can hold an ALE
  link and lives as long as its link ("ALE link control", "How long a link lives").
- `send-wait-s` = 60, the longest a message from SIS waits for a radio.
- `radio-table` and `services-dir`: where it reads the radio table and the service tables.
- `sap-operator` = 13 and `sap-automatic` = 14: the two client SAPs it accepts (part 3).
- `core-unit`, the core's systemd unit by its whole name (`NAME.service`), the only peer
  it serves SIS to, on `/run/gale-rx/sis-<service>.sock` (D11, below).
- `core-cgroup`, empty by default: the control group's path to serve in place of the one systemd
  gives for `core-unit`. With it set, systemd is not asked. It is for the tests, and for a host
  whose systemd cannot be asked.
- `waveform-mode` = `600S`: the gale-tx mode of every burst it builds, and `gale-tx`, the path of
  gale-tx (default: beside gale-rx).
- The SIS sockets sit beside `control-socket`, in its directory. With no control socket, no SIS
  socket is opened.
- `names-file`, empty by default: the core's naming file, which the controller writes from the
  channel table of record at start and on every `channels_reload` (below, "The channel table",
  "The core's naming file"). Empty: the controller writes none.

We take the standard's structure and names, not its on-air protocols: no AME headers, no CONEX,
no HNMP. Stage 1 targets a table D-I Level 1 networking controller [4, D.4.2.6]: it controls the
radio through the link controller, delivers to a named station, and does no automatic routing.

## Standards followed, and departures

Each interface and table here says which standard of roadmap section 3.4 it follows, or why not
[1, section 3.4; rule "Standard first"].

| Interface or table | Follows | Departure, and why |
|---|---|---|
| The interface to the networking controller | 141B D.4.2.8 [4]: link control, link quality reporting, network messages. The network message travels over STANAG 5066 Annex A (SIS) [5], decision D11 [1] | SIS alone, with no field added ("lean SIS now"). The service is the socket the core connected to, and the SAP says operator or automatic. The channel is the controller's choice, and the y stays in the core. Link control, status and grants are local requests. Below, "The interface to the networking controller" |
| The radio table | 141B Appendix H, the HF MIB [4]: the radio group, `antennaTable`, `patchConnectionsTable` | Below, "The radio table" |
| The channel table | HF MIB `hfChannelTable`, `hfChannelSetTable` | One file per service, owned by the controller (stage 2). It is keyed by the channel's label, not by `hfChannelIndex`, and carries its service. One frequency and one mode per row stand for `hfChannelRxFreq`/`hfChannelTxFreq` and `hfChannelRxMode`/`hfChannelTxMode`, because every channel here is simplex. The scan sets (`hfChannelSetTable`) are the services' `receive.scan_plan`, which the controller gives the scanner. Below, "The channel table" and "The scanner" |
| The scanner's orders | 141B D.4.2.8.1 and D.4.2.8.2: link control and link quality reporting, below the networking controller | Local requests on the controller's socket, as for the FT-897D. The scanner's own socket is the driver's, and only the controller reaches it. Below, "The scanner" |
| Priority | 141B D.5.2.5.1 precedence and 5066 priority name the same idea | Ours is "priority in the table" (statement 5 of [1]): one number per service and use, from the service table |
| Link quality reports | 141B Appendix A LQA; HF MIB `aleLqaMatrix` | No new report in stage 1 (below) |
| The order to gale-key | None: it is one station's internal PTT gate | Our JSON socket, gale-key's own [2] |
| CAT | None: roadmap section 3.4 found no standard for one radio's own CAT commands | Protocol families in the controller's own code and one data file per radio (D16 [1]). Below, "Radio drivers" |
| The scanning call and the scan | 141B A.4.2.1 (2 channels per second), A.5.2.5.1, A.5.5.3.1 (Tsc, 2 Trw per channel), A.5.5.3.2 (stop scan on TO self, Twce), Table A-XV (Ts = C x Td, Tsc >= Ts, Ts max, Twce = 2 Ts), Annex B (Twrt = Twr + Tt) | The scanning receiver is not the radio that answers: the RSP2 hears the call and the FT-897D, moved to the channel during Tsc, answers it. A wideband receiver decodes every channel of a window at once, so the rate is met per cycle (Ts = C / 2 s) and not by stepping one channel at a time. The caller calls on one channel and does not move to the next scanned channel when no response comes (A.5.5.2.3, A.5.5.3.1 "normally"). While the scanner reads WWV it hears no call. Below, "A call heard on the scanner" |

## The TX indicator's question

No standard governs it. `cpu_activity` carries `tx`: `{"keyed", "unknown", "orders"}`. The core's `tx_state` reads it for the
screen's TX indicator. The controller answers from memory. It does not ask gale-key, CAT or the Pi.

- `keyed`: a key order is open, from the order to its end. It is not the PTT line. It starts before PTT on, and an order that
  is then refused also shows for a moment. Every key order of the controller is in it: messages, ALE frames (with link
  quality polls and their answers), ARQ frames, and the bench and first on-air steps.
- `unknown`: an order got no usable answer. On a radio head this holds until the controller starts again. On gale-key it
  holds for the order's time limit.
- `orders`: how many key orders were made since this start. A change shows a key that began and ended between two questions.

It does not cover a transmission that the controller did not order: the engineering take-over, `tools/radio_walk.py`, the
hand microphone, VOX or the controls of the radio, and a carrier that a CAT tune command starts. After a start of the
controller during a key it reads not keyed.

## No radio

`radio = none` in `gale-rx.conf` runs the controller on a computer with no radio. No standard
governs it. `scripts/install.sh` writes it.

- It serves the control socket. It opens no serial port, no sound card and no SIS socket. It reads no
  radio table, follows no schedule and asks no gale-key.
- It answers `status`, `cpu_activity`, `channels`, `channels_reload`, `scan_status`, `services_on`
  and `step_cancel`. It refuses every other request. So nothing keys, tunes or orders a transmission.
- `status` carries `no_radio: true` and `connected: {radio, sound_card, receiver}`, all false.
- The value is `none` or the key is left out. Any other value is a stop.

`tools/radio_install.py` removes the line and writes `scu17-serial` when it installs a radio. The
controller takes the change at its next start.

A CAT radio row that names `cat_port` is opened by that link and needs no `scu17-serial`: the adapter need not have a
serial number. A row with no `cat_port` is the SCU-17's, with its pinned serial number.

## The radio table (Data link and Physical)

Radios are data, like services: one row per radio, and nothing assumes there is only one [1,
rule "Never one radio"]. The table is `/etc/greybeard-ale/radios.json`, one JSON object, owned by
root and writable by no one else, like the service tables. Each radio the controller drives by
CAT has a data file beside it, `/etc/greybeard-ale/radios/<file>.json`, owned the same way (below,
"Radio drivers"). The installer writes them from the masters, `plans/radios.json` and
`plans/radios/`. The controller reads them once, at start, and refuses the table whole on any
error, a data file's included. With no radio table the recording still runs, no radio is tuned,
because the controller does not know which radio it drives, and every claim and send is refused
with the reason.

```json
{"version": 1,
 "radios": [{"radio": "ft897d", "hfPortDescr": "...", "hfChannelType": "simplex",
             "transmit": true, "receive": true, "freq_range_hz": [low, high], "modes": ["DIG"],
             "driver": "gale-rx", "ptt": "gale-key", "driver_file": "ft897d.json",
             "radioActiveAntenna": 1, "radioScanSet": null},
            {"radio": "rsp2", "hfChannelType": "listen", "transmit": false, "driver": "ale-scan",
             "driver_file": null, ...}],
 "antennaTable": [{"antennaIndex": 1, "antennaModel": "...", "antennaMode": "RxTx"}, ...],
 "patchConnectionsTable": [{"patchPortA": "ft897d:data", "patchPortB": "scu17:codec",
                            "patchConnectionStatus": "seized"}, ...]}
```

| Column | HF MIB name, or departure |
|---|---|
| `radio` | Departure: the MIB's radio group describes the one radio of the device it is read from, so it has no name column. Ours names each row, because the station has more than one radio |
| `hfPortDescr` | `hfPortDescr`, the description of the equipment on a port |
| `hfChannelType` | `hfChannelType`'s values: `simplex` (transmits and receives, one at a time), `duplex`, `listen` (receive only) |
| `transmit`, `receive` | Departure: the MIB states these through `hfChannelType` and `antennaMode`. Kept as plain booleans, because the controller picks a radio by them |
| `freq_range_hz`, `modes` | Departure: no MIB column. The controller picks a radio whose range and modes hold the channel |
| `driver`, `ptt` | Departure: no MIB column. Which program drives the radio (`gale-rx` by CAT, `ale-scan`), and which program keys it (`gale-key`). Any number of rows may have driver `gale-rx`, and at most one of them transmits, because gale-key keys one radio. That one is the radio the receive schedule drives; with none that transmits, the first by name |
| `driver_file` | Departure: no MIB column. For a row with driver `gale-rx`, the name of its data file in `radios/` beside the table (below, "Radio drivers"); `null` for every other row. The row's `modes` must all be in the data file |
| `recordings_dir` | Departure: no MIB column. Optional. The folder under `STORE/greybeard-ale/TERMINAL/` that holds this radio's recordings (below, "Each radio's recordings folder"). One folder name: lower-case letters, digits, `_` and `-`, at most 32, starting with a letter or digit. Absent reads as `rx897`, the folder every station used before the column existed |
| `sdrInput` | Departure: local physical input selector, optional on the receive-only `ale-scan` row. Use `H`, `A`, `B` or `C` as supported by the receiver model. When omitted, the receiver uses its model default. The scanner launcher passes it as `--antenna`. The engineering recorder uses it unless an explicit input is supplied. An invalid value or an input the receiver does not support is refused |
| `radioActiveAntenna` | `radioActiveAntenna`, an `antennaIndex` in `antennaTable` |
| `radioScanSet` | `radioScanSet`. The MIB's value is a list of `hfChannelSetTable` indices. Ours is text naming the scan sets, because the scan plans are the services' |
| `antennaTable` | `antennaTable`, with `antennaIndex`, `antennaModel` and `antennaMode` (`RxOnly`, `TxOnly`, `RxTx`). `antennaType`, `antennaPolar`, `antennaMaxPower` and `antennaAzimuth` are left out: nothing reads them |
| `patchConnectionsTable` | `patchConnectionsTable` with `patchConnectionStatus` `seized`. Departure: the ports are named as text (`ft897d:data`), not by `patchRankA`/`patchPortA` numbers, because the station has no automated patch panel. The table records fixed wiring |

The MIB's run-time objects `radioChannel` and `radioKeyed` are reported in `status`, not stored.
`radioTxFreq`, `radioTxMode`, `radioRxFreq` and `radioRxMode` stay below the interface: only the
`radio` reply carries the dial.

**A request names no radio.** The controller picks the radio that can do it. For a send that is
a radio with `transmit` true, driven by this controller, whose range and modes hold the channel:
today the FT-897D only. For a receive claim it is a radio with `receive` true, a receive-only one
first, so the transmitter stays free for sends. Claims and priority are per radio. Every reply and report that concerns a
radio names it.

### Each radio's recordings folder (Data link)

The recorder records the radio the receive schedule drives (the radio table's rule above: the one
that transmits, else the first by name). Its recordings and their `CAPTURE.modems.json` land in
`STORE/greybeard-ale/TERMINAL/<recordings_dir>/rec/` and `.../<recordings_dir>/captures/`, where
`<recordings_dir>` is that row's `recordings_dir` and `TERMINAL` is the station's `terminal`.
The mover, the store probe and the store's folder checks all read the folder from the row, so a
station's second radio, or a different radio, gets a folder of its own through its table and never
through the code.

| Station | Row | `recordings_dir` | Where recordings land |
|---|---|---|---|
| Gangleri (`plans/radios.json`) | `ft897d` | `rx897` | `STORE/greybeard-ale/gangleri/rx897/` |
| Har (`plans/radios-har.json`) | `draws857` | `rx857draws` | `STORE/greybeard-ale/har/rx857draws/` |

**Gangleri's records stay where they are.** The FT-897D row sets `rx897`, so its recordings keep
landing in the tree that already holds them. Nothing is moved, renamed or rewritten, and a new
column value never applies to a recording already on the store. A row with no `recordings_dir`
reads as `rx897`, so a table written before the column existed keeps its folder. Every table the
repo installs names its folder.

**A refused radio table writes nothing to the store.** The folder is then not known, so the store
probe answers not usable with the reason (logged as `STORE-UNUSABLE`), the mover refuses to run,
and recordings wait in the local buffer until the table loads. The legacy folder `rx897` applies
only when there is no radio table file at all, the case of a Gangleri older than the table.
The listing's `source` is the name of the same row.

**No two rows share a folder.** The loader refuses a table in which two rows name the same
`recordings_dir`. With no radio table file the folder is `rx897`, the same as a row with no column.

**For the deploy: the core finds recordings by `--radio-recordings`.** That argument names the
folder per radio. It must read the same folder as the row: Gangleri's `rx897`, Har's
`rx857draws`. Change the table and the core's argument together. The controller reads the table
once, at start, so a changed `recordings_dir` takes effect at the next restart of gale-rx.

### The recorder on a stream (Physical, the patch)

The live receivers can join the radio's RTP L16 stream directly. The recorder's
tap depends on the effective `audio-source` in `gale-rx.conf`. Check
`tools/gale_rx.py` (`audio_source` and `recorder_argv`) and the
[receiver inventory](receiver-inventory.md) before assuming the taps match.

| `audio-source` | Recorder child |
|---|---|
| empty (the default) | `arecord` on `audio-card` |
| `rtp:GROUP:PORT[:IFACE]` | Modem's `tools/live_110a.py cat` joins the group. Requires `channels = 1`. |

The child writes what `arecord` writes, raw S16_LE 48 kHz mono on stdout, and gale-rx reads it the
same way (`pump_audio`). Both inputs use the same FLAC naming and sidecar schema. The log keeps the `arecord-start`, `arecord-retry` and `arecord-ended` event names for
the child whichever it is, so log readers need no change.

**A gap is recorded, never hidden.** A lost packet, a timestamp jump, or the new stream of a
restarted sender is filled with silence of its length, so the recording keeps its timeline. The
child reports each fill on stderr with the absolute frame index in its PCM output.
When gale-rx closes a segment, it clips each fill to the segment and records
`sample_frame` (the zero-based FLAC offset), `filled_frames`, `ms`, and its
`window_s` in `overruns`. Decoders already mark a burst that crosses an overrun.
For either input, the closed sidecar also records `wall_seconds` and
`wall_minus_audio_seconds`. The difference compares scheduler timestamps with
the FLAC duration. Startup, buffering and shutdown can contribute to it, so the
difference alone cannot locate missing audio. A capture
overrun at the sender, on the card itself, is sent as a timestamp jump with the RTP marker bit set
(`tools/rtp_send.py`), so it reaches the sidecar the same way. With no packet for 2 s
(`CAT_SILENCE_S`, `tools/live_110a.py:59`) the child exits 3. gale-rx then does what it does when
`arecord` ends (`rec_reap` `:2912`, `rec_fail` `:2907`): it logs `arecord-ended`, closes the
segment, reports the follow `lost`, and starts the child again with its backoff. A dead sender
shows as an ended capture, never as quiet audio.

**The sender.** `tools/rtp_send.py` reads the card's capture side by alsa-lib, mono S16_LE 48 kHz,
and sends RTP L16 (payload type 96, 480 samples a packet) with RTCP sender reports every 5 s. Its
wire is the 857Draws unit's (phoenix_nest_mars `stations/draws-pi/bin/draws-rtp`, its model).
Sample time is the card's ALSA status timestamp, kept as the smallest offset over 10 s, on the
host's clock. The SDES NOTE says `time=NTP` while `timedatectl` reports the clock synchronized,
and `time=none` otherwise. It opens no playback device, keys nothing and talks no CAT.

| Station | Radio | Stream | Sent with |
|---|---|---|---|
| Gangleri | `ft897d`, the SCU-17's `CODEC` | 239.192.85.9, RTP 5008, RTCP 5009, on `lo` (`audio-source = rtp:239.192.85.9:5008:lo`) | TTL 0 on the loopback interface: it stays on Gangleri |
| Har | `draws857`, the Pi's DRAWS port | 239.192.85.7, RTP 5004, RTCP 5005 | the Pi's `draws-rtp send`, TTL 1 on the LAN |

The 897's port differs from the 857's, so a receiver bound to the wildcard address on 5004 never
takes it.

**Why `lo` on Gangleri.** Gangleri's firewall (ufw) drops inbound traffic on `eno1` that no rule
allows, and multicast a host sends to itself on `eno1` comes back in through that filter. Measured
2026-11-30: 200 packets sent with TTL 0 on `eno1`, 0 received; the same on `lo`, 200 received.
Traffic on `lo` is accepted, so the stream uses it and the firewall is not changed.

**Socket buffers.** The readers ask for 1 MiB (`RCVBUF`, `tools/live_110a.py`), and the kernel
doubles it up to `net.core.rmem_max`. Gangleri carries Har's file, `/etc/sysctl.d/60-draws-rtp.conf`
(`net.core.rmem_max = 1048576`, the same bytes), so each reader gets 2 MiB, about 20 s of the
stream. The kernel default, 212992, gave 425984 bytes, about 4 s. A socket takes the limit when it
opens.

**Departure:** Gangleri has no GPS PPS. Its sample times are on NTP (systemd-timesyncd), good to a
few milliseconds, not the Pi's PPS.

### A station with no schedule (Data link)

A station whose services all have `receive.schedule_source` null has no receive schedule, and
none is expected (Har). The controller then never reads a schedule copy and never starts a
refresh. It logs `schedule-not-used`, once at start, with the reason, and never `schedule-missing`
or `schedule-refresh-start`. A SIGHUP does not start a refresh either. The radio is tuned to the
park the service tables name (above, "Services on and off"). A station with at least one service
that names a schedule source keeps the schedule copy, its refresh and `schedule-missing`, which
there means a copy is absent. With no service table loaded the controller does not know, and the
schedule code runs as before.

### The words the controller hears (Data link)

The scanner writes the ALE words it hears to its service's word log. A station with no scanner
(Har) has none, and the core's `incoming` and `last_word` read only that log. So the controller
writes the words it decodes from its own radio's recordings to the same log.

**What the core reads** (phoenix_nest_mars `src/appliance-core/src/station_view.cpp`, `word_feed`,
`read_word_log`, `newest_words_file`, `parse_word`, `service_words`). For a service it reads one file,
the newest by name of `words-*.jsonl` in the folder the service table's `data.word_log` names
(`<terminal>/x` is `STORE/greybeard-ale/TERMINAL/x`), the last 512 KB of it, a line at a time, in file order. A
line is a JSON object with `unix`, `khz`, `sinad`, `type`, `chars` and a non-empty hex `word`;
`service`, `engine`, `window` and `gap` are read when present, and other fields are ignored. Words of
one channel more than a few seconds apart are separate transmissions, and `incoming` is a call heard
within `incoming_s` (default 60) of now. The core reads **one file per service**: a second file for
a second radio would be read only if its name sorted last, and the other would be hidden. So the core
supports one shared day file per service, not a file per radio.

**How two writers share it.** The scanner and the controller both append to that day file,
`words-YYYYMMDD.jsonl` (UTC day). The controller appends whole lines in one write to a file opened
for append, under an exclusive `flock`, as `tools/store_catchup.py` does, and skips a line the
file's last 512 KB already holds, so landing the same recording twice writes nothing twice. The two
writers never hear the same audio (the scanner's radio is the RSP2, the controller's the FT-897D or
the 857Draws unit), and each row names its radio and its engine. A row the controller appends is
later than the time it carries, so a day file can hold a word older than the one before it. The core
reads in file order and does not need them sorted.

**What a row holds.** The same columns the scanner writes, `utc`, `unix`, `clock` (`host`), `khz`,
`window` (0: a recording is not a scan window), `type`, `chars`, `word`, `offset_hz`, `fec`, `votes`
and `sinad`, with `engine` `gale-rx`, `service` (the service of the channel the recording was made
on), `radio` (the radio table's row name) and `label`: the label of that channel in the channel
table, from the sidecar (a park's own channel or a net's plan channel), never a dial. The core
names a dial "by its `label` when the file carries one" (its `docs/api.md`, the radio side), so a
row with a label is named by it, not looked up by `khz` in the core's naming file (issue #29). The
words are ale-rx's hard-decision pass of the
recording (the soft pass decodes the same audio again), those not marked uncorrectable. `unix` is
the recording's start plus the word's time in the recording. A recording made with no tuned
channel of a service with a table has no service, and writes no words.

**When.** The mover appends a recording's words when it lands the set on the store, with the
listing. The recorder's loop and the decode never touch the store. The sidecar names the radio, the service and the channel label, never the dial: the mover reads the dial from the channel table when it writes the row. So words reach the log after the
recording's segment ends (a slot or hour boundary), after the decode, and after the mover's settle
time. They show the call in `transmissions`, `last_word` and the heard stations at once, but a call
is `incoming` only when it ended within `incoming_s` of the read. **A call heard on a recording is
never within 60 s of the next read**: live `incoming` on a station with no scanner needs a live ALE
decode of the radio's audio, which this controller does not do.

**Where.** The folder is the service table's `data.word_log` (the core's own rule). The controller
makes the folders below the station's `TERMINAL` folder that the path names, on the store's file
system, never the `TERMINAL` folder itself, and the log is mode 644, as a word log is not a recording.
Only a `<terminal>/...` or an absolute `word_log` is written. A relative one is not, and is logged
once. With the store unusable, nothing is written; the words stay in the private file beside the
recording and go with it when the set moves. A failed append is logged and not retried.

## The channel table (Data link)

The channel table belongs to the link controller. It is the one table of record for each
channel's label, frequency, mode and service (HF MIB `hfChannelTable`) [1, section 3.2]. Every
other channel list is an import of it, checked against it, or a scan set built from it. The core
keeps channel labels only.

**Where it is.** One file per service, `/etc/greybeard-ale/channels/<service>.json`, under the
same rules as the service tables (`docs/services.md`, "Where the tables live" and the loader's
rules 1 to 3 and 6): owned by root and writable by no one else, a file that fails a rule refused
whole with the reason, and no frequency ever logged or printed. It is read at start and on the
operator's `channels_reload` (below), a departure from the loader's rule 1 written down there. Together the
files are one table. They are split by service so that a public service's channels ship from
the repo (amateur: the master `plans/channels/amateur.json`) and a restricted service's stay on
the station. The loader is `tools/channels.py`.

**The installer (Network management).** `scripts/install_rx_root_gangleri.sh --channel-tables`
writes each `plans/channels/<service>.json` there, root's 0644 in a root 0755 directory, with
the tables of step 9: checked by the loader on a private copy before anything is written, a
file it replaces kept first in the tables' backup, and put back when what is installed differs
from what was checked. A channel file an earlier install left there that the repo does not ship
(a restricted service's) is checked with them, left in place, and kept root's 0640 for the
station user's group. Because the directory's presence switches the table of record on (for the
controller and for the scanner's scan set, below), the installer writes nothing there without
`--channel-tables`: it checks the files and says the table is off.

```json
{"version": 1, "service": "S",
 "channels": [{"label": "<LABEL>", "dial_hz": 0, "mode": "USB"},
              {"label": "<LABEL>", "dial_hz": 0, "mode": "USB", "use": "<USE>", "ant_rx": 1, "ant_tx": 2}, ...]}
```

| Column | HF MIB name, or departure |
|---|---|
| `service` | Departure: no MIB column. It equals the file's stem and names a service that has a table. A file whose service has no table is loaded and none of its rows is tuned or scanned |
| `label` | Departure: `hfChannelIndex` is a number. Ours is the label the screens and the nets use, 1 to 32 of `A-Za-z0-9 _.+-`, starting with a letter or digit. A label is unique in its service; the same label in two services is two channels |
| `dial_hz` | `hfChannelRxFreq` and `hfChannelTxFreq` as one value, because every channel here is simplex. Whole Hz at the row's dial. ALE follow-on traffic dials must be on 100 Hz boundaries |
| `mode` | `hfChannelRxMode` and `hfChannelTxMode` as one value. [The controller's channel record](../tools/gale_rx.py#L3987) maps USB rows to DIG (statement 9 of [1]) and assigns other rows no tunable mode. [ALE follow-on selection](../tools/channels.py#L167) can match USB or LSB on the wire. [The controller's follow-on move](../tools/ale_ctl.py#L1314) refuses a row with no tunable mode |
| `use` | Optional. Departure: no MIB column. What the channel is for, as the screens show it: 0 to 40 printable characters, never a frequency (no run of four digits). Left out, the core keeps the use it holds |
| `ant_rx`, `ant_tx` | Optional, Physical. The tuner ports the channel receives and transmits on, `1` or `2` (`docs/ldg-tuner.md`, rule 7). Left out, each is 1 |
| `ale_net`, `ale_role` | Optional pair for AQC-ALE follow-on. [The loader](../tools/channels.py#L103) requires a net of 1 to 32 letters, digits, underscores or hyphens, starting with a letter, and a role of `calling`, `data` or `voice`. Omit both to keep the row outside the follow-on mapping |

[Follow-on selection](../tools/channels.py#L167) considers eligible traffic rows in table order
within the calling row's service and net. A received offer must match exactly one eligible simplex
row by dial and sideband. The service's keying rules apply to the target, and callers may request
voice only under operator control. The shipped amateur table maps the park channel to one data
and one voice target. The exchange requires AQC enabled for the service and a standing
`ale_follow_on` reply grant on the called station. See [ALE follow-on channels](ale-follow-on-channel.md).

A channel's service is its file's. A row is a channel of a service only when that service has a
table (`tools/services.py`). It is never read as MARS or as any default.

**The imports and the scan sets.** The eight copies of roadmap section 3.2, and what each becomes:

| Copy | Becomes |
|---|---|
| The core's channel plan | An import: labels and services only. `tools/core_channels.py` loads it from the table of record and sends no frequency and no mode (below) |
| The 8 HFN rows in the core's plan | Rows of the amateur channel table, `plans/channels/amateur.json`; the core gets their labels |
| `plans/amateur/hfn` | A scan plan (`receive.scan_plan`). Each `chan` line is checked against the table |
| `local/net_plans/*.plan` | Scan plans of their service, checked the same way |
| `checkerboard.json` | The net schedule's source (`receive.schedule_source`). Its designators are checked against the table, and the schedule tunes a designator only as a row of it |
| gale-rx's park files | Retired. A park is the service's `receive.park_channel`, a label tuned from the table. The controller tunes it: while a service that is on has a `park_channel` that is a USB row of its own channel table, the park is that row's dial, whatever `park.txt` says, and `park.txt` is neither read nor written. `park.txt`'s dial is read for one release, only when no service on has such a `park_channel`, and only to name a label; a dial that names no row is not tuned. The dial lives in the channel table of record and nowhere else |
| The tuner's memories | Physical, the tuner daemon's own: L and C per label. The controller tells it the label (below, "The tuner"). It holds no frequency of record |
| `local/merged/*` | Retired. The scan set is built from the tables by the controller (below, "The scanner") into the controller's own folder, and never edited |

**The check.** A scan plan's `chan HZ LABEL SERVICE` line, and a `record` or `voice` line's
`HZ:LABEL`, must name a row of the table with that service, label and dial (within 50 Hz, the
core's match). A plan with a line that does not is refused whole, with the label named and no
frequency. A window dial with no `chan` line takes the service of its plan's `service` line and
must be a row of that service. A dial no table holds is not scanned.

**What the controller reads.** The channel table of record, `/etc/greybeard-ale/channels/`
(`install_rx_root_gangleri.sh --channel-tables`), is the only source of a channel's dial and mode.

### The view and the reload (Network management; stage 3)

The operator's CHANNELS screen shows the table of record and orders its reload, with no terminal
and no root step. The order goes from the kiosk to the core and from the core to the controller,
each to the layer next to it. The core keeps labels only. It shows the table's rows and modes
from the controller's reply and stores neither the modes nor the reply (the core's `docs/api.md`,
`channels_list` and `channels_reload`).

- `{"cmd":"channels"}`, read only:

  ```json
  {"ok":true,"record":"table of record","loaded_at":"2026-11-29T15:00:00.000Z","from":"start","count":2,
   "channels":[{"label":"<LABEL>","service":"S","mode":"USB","tuned":true},
               {"label":"<LABEL>","service":"S","mode":"USB","tuned":true,"use":"<USE>","ant_rx":1,"ant_tx":2}],
   "refused":[],
   "names_file":{"written_at":"2026-11-29T15:00:00.000Z","rows":2,"left_out":0}}
  ```

  - `record` is `table of record` when the directory is there, else `none`, with `why`; the
    stage 1 fallback's rows are not listed, because they are not the table of record.
  - `loaded_at` and `from` (`start` or `reload`) say when the table in force was read.
  - `channels` are the rows in force, services in name order and rows in file order: `label`,
    `service`, the table's `mode`, and `use`, `ant_rx` and `ant_tx` when the row has them. There
    is never a `dial_hz`.
  - `tuned` is true when the controller tunes the row: a USB row of a service that has a table.
  - `refused` lists the files refused when the table in force was read, as `file` and `why`.
  - `names_file` is the last naming file written, or `null` when `names-file` is not set or none
    was written, with `names_why`.
- `{"cmd":"channels_reload"}` reads the directory again, through the same loader and its rules,
  and puts the new table in force in the controller's loop, between tunes. The next schedule tune
  and the next send take it. It then rewrites the naming file, and in a thread it builds the scan
  set again from the new table, as `services_on` does. The reply is `channels`' reply with
  `from` `reload`, plus `changed` and `scan`:
  - `changed` is `added`, `removed` and `changed`, each a list of `{label, service}`. A row
    whose dial, mode, use or ports differ is `changed`, and the reply never says which of them.
  - `scan` is the scan set's result (`ok`, `plan`, `scanned`, `why`), or `null` with no scanner.

  A reload is refused, and the table in force kept, when:
  - "no channel table of record (channels-dir): nothing to reload". With no directory the stage 1
    fallback stays.
  - "a claim is held or a send waits: reload when the radios are free". No send is tuned from one
    table and keyed on another.
  - "the reload is refused whole: a file is refused; the table in force is kept", with
    `refused`. At start a refused file only leaves its service out. At reload the whole table is
    refused, so that a reload never drops a service's channels while the station runs.
  - "no channel loads: the table in force is kept".

  Each reload logs `channel-table` with `source=reload`, its count and the counts of `changed`.
  A refused one logs `CHANNEL-TABLE-RELOAD-REFUSED` with the reason. No line carries a dial.

**The privilege boundary.** Root writes the table of record, and only at install. The installer's
`--channel-tables` copies each public file from the repo and leaves a restricted service's file
in place (above, "The installer"). Nothing writes it at run time. The reload only reads it, as the
station user gale-rx runs as. Every public file is root's 0644, and a restricted one root's 0640
for the station user's group, so the reload needs no root step, no root-owned unit and no path
unit. No request the kiosk or the core can make reaches a writer of `/etc/greybeard-ale`. The
loader's owner rules hold on every read, so a file the wrong owner put there is refused at a
reload as it is at start. Restricted values stay on the station. No reply or log line carries a
dial, and the naming file is the station user's 0600, never in the repo.

**No one edits a channel's dial from the kiosk.** The channel table is under `docs/services.md`,
"Where the tables live", which says "Shipped and locked. The kiosk shows the tables ... It never
edits them, and no API call writes them. A change is a new table, written by the installer." No
request here writes the table. The core's API has no call that carries a dial (its `docs/api.md`,
`channel_put`). The kiosk edits only the core's label entry for a channel: label and use.
For a row of the table of record it does not change the service and does not remove the
row, because the table gives both (the core's `docs/api.md`, `channels_reload`).

**Departure from the loader's rule 1.** The service tables and the radio table are still read at
start only. The channel table is read at start and on `channels_reload`. Without the reload, the
operator's step would be a restart of gale-rx: a root step through systemd, and a gap in receive.
A reload changes nothing the service tables decide, and it is refused while a radio is claimed.

**Stage 1 compatibility, one release.** With no `/etc/greybeard-ale/channels/` directory the
controller reads the core's channel plan file as in stage 1 (`radio_mode.read_channel_table`, the
file the host file's `channel-plan` names) and logs `CHANNEL-TABLE-FROM-CORE-PLAN` once. Only the
station's channel table sets the tuner port (Alex, 2026-12-25), so in this fallback the port is
always 1: the plan holds operator entries, and its `ant_rx` and `ant_tx` set nothing. With a tuner
fitted, a key on a channel whose plan row holds anything but 1 in either is refused before the
tuner is asked: "the station's channel table does not give this channel's antenna port, and the old
entry names another one: give the station its channel table of record with this channel's ports:
not keyed". No `channel_put` changes a plan row's ports, so the table of record is the only way to
key that channel. Receiving on it is on port 1. With no tuner fitted it keys. The core
keeps labels only now: a row it wrote before keeps its old frequency and mode columns, and a row it
added since has `0` there. Such a row has no dial, so it is not a channel of this fallback and is
never tuned; only the table of record gives it one. gale-key's installer no longer writes
`channel-plan` (below, and `docs/gale-tx.md`), so a station whose gale-key is installed again has no
fallback at all: it tunes from the table of record, and the two go in at the same deploy. With the
directory, the core's plan is never read for a frequency.

**`tools/core_channels.py`** (Network management) loads the core's channel plan, which holds
labels only (the core's `docs/api.md`, "Services" and `channel_put`), from the table of record:
`channel_put` with `name` (the row's label, the core's designator), `label` (the same, when it
fits the core's everyday-label rule: 1 to 16 letters, digits or `- / . _`, with a letter),
`service`, and `use` when the row carries it. The core takes no tuner port: it ignores `ant_rx` and
`ant_tx` in a `channel_put`, with a note. It never sends a frequency or a mode, and reads none back. A row the core holds in another service is not moved without
`--move-service`. Its other sources (scan plans, `checkerboard.json`, a park file) give it labels
only; a dial it reads there is used to check that the sources agree, and never leaves the tool.

**The core's naming file: an interim, and a written departure (Network management).** The core
names a heard dial (a word row's or an LQA row's) from its `scan-plan` file alone: its own plan
holds no dial (the core's `station_view.cpp`, `ChannelNames::name_hz`). A station whose scanner
runs `local/scan/scan-<hash>.plan` has no file there, so every call and heard station is named
`unlisted`. `tools/channels.py names-plan --out PATH` writes the table of record's USB rows as that
file's `chan DIAL_HZ LABEL SERVICE` lines, mode 0600, and the core's `scan-plan` setting names it.
This gives the core dials, for naming only. It departs from "the core keeps labels only", and it is
on the station only, never in the repo. With `names-file` set in `gale-rx.conf` to the path the
core's `scan-plan` names, the controller writes the same file itself, with the same lines and
mode. It writes it at start and on every `channels_reload`, from the table in force, and only when
no channel file is refused (a refused file would drop that service's names). It writes nothing
when the table of record is off. The core reads that file afresh on each request that names a dial
(`ChannelNames`, built per request in `station_view.cpp`), so it needs no restart.
`channels.py names-plan` stays for a station without the setting. The lasting fix is for the scanner to write the channel's label into each word row, and for
the core to name from that, as its `docs/api.md` already allows ("its `label` when it carries one").
The controller's rows carry `label` (above, "What a row holds"; issue #29); the core's `parse_word`
does not read it yet. When the core names from it, this file and the setting go.

## The scanner: the RSP2's driver (Data link and Physical)

The scanner (ale-scan, with the decoding engine ale-engine) is the RSP2's driver under this
controller [1, D9]. It is the radio table's row `rsp2`, driver `ale-scan`. It scans many channels at
once and never touches the FT-897D. The controller gives it its work, and the core asks the
controller, never the scanner [1, rule "One controller"].

- **Data link:** the scan set (which channels, by service), holds, recordings and the trim. These
  are the controller's orders.
- **Physical:** the RSP2's tuning, sampling and decoding. These stay the scanner's own.

### The scan set

The scan set is the scanner's channels: every channel of each service that is **worked and on**
(below), taken from that service's `receive.scan_plan`. The scan plans follow the HF MIB's
`hfChannelSetTable`: each is one service's scan set, and the radio row's `radioScanSet` names them.
The controller builds the scanner's plan from them with `tools/merge_plan.py`, for any number of
plans. The same build runs in the scanner's launcher, so the two cannot differ:

- Each service's channels are packed into windows of their own. No window holds channels of two
  services: the station never forwards between networks [1, section 2].
- Each `chan` line names its service. Each plan names its service with a `service S` line. A
  `world` line is read as `service` for one release.
- A service whose table says `overflow_engine: false` gets a `local-only S` line. No window of S
  goes to the overflow engine or the spool.
- A service whose table says `trim: auto_only` gets a `trimmable S` line (the trim, below).
- One service's `scan_plan` may be a net schedule (a `.txt`, `tools/checkerboard.py`). In its net
  slots that service's slot plan is scanned alone and held, as today. In its free slots the slot
  plan is merged with the other services' plans. Two services with a schedule are refused, and
  both are named.
- Every plan's `chan` lines are checked against the channel table of record (above).
- The built plan holds restricted frequencies. It is written mode 0600 into the controller's scan
  folder, `<station-dir>/local/scan/`, and never into git.

**Services on and off.** A service is in the scan set when its table says `worked: true` and the
operator has it on. The operator's list belongs to the core, as Network management: the core's
setting holds the list of services worked [1, stage 2, Core]. The core gives it to the controller
with `services_on` (below), at the core's start and whenever the operator changes it. The
controller keeps the last list in `<station-dir>/local/scan/services-on`, so a restart scans what
was on before. It is the only writer of that file. With no list yet, every service whose table says
`worked: true` is on.

- **Off:** the controller rebuilds the plan without that service's channels and orders the scanner
  onto it (`plan`, between visits). Its words, captures and LQA stop.
- **On:** the controller rebuilds the plan with the service's channels and orders the scanner onto
  it.
- **Off and on again gives back the same plan** (Data link). The built plan is named by its text,
  so the same list, tables, trims and slot build the same file. The controller orders it unless
  the scanner already runs it and no other plan it ordered is still pending: the scanner reports
  the plan it runs until it swaps between visits, so an off then an on within one cycle is
  ordered again, and never left on the plan of the off.
- **A service the scanner was not started with.** The launcher starts ale-scan with `--services`, the services
  worked when it starts. ale-scan refuses a plan that names any other ("service S is not one this scanner was
  started with (--services)", `src/ale_scan.cpp` `load_plan`), because no service is scanned without its own
  folders. A table installed while the scanner runs is such a service. When the scanner refuses a plan for this
  reason, the controller keeps the list and restarts the scanner (`systemctl --user restart ale-scan.service`,
  `tools/scan_driver.py`). The launcher then builds the same scan set from the tables and the list, with the new
  service's folders, and `services_on` answers that the scanner is restarted. Every refused plan is logged as
  `scan-plan-refused` with the scanner's reason (`error`), and the restart as `scanner-restart`. Any other refusal
  puts the list back as it was.
- A service whose table says `worked: false` can never be turned on.
- The list always names at least one service with channels: the scanner has no empty plan. An
  order that would leave none is refused: "at least one service must be scanned".
- The FT-897D's receive schedule (above) follows the same list: a service that is off gets no
  schedule slot and no park.

**The launcher** (`scripts/ale_scan_gangleri.sh`) reads the tables through the one loader. It
gives each worked service its own folders from its table's `data` columns: `word_log`,
`captures`, `spool`, `store` and `fallback` (`docs/services.md`). It starts the scanner on the
scan set as it stands. Each word the scanner prints carries its channel's `service`, and carries
`world` with the same value for one release. The day log writes each service's words to that
service's `word_log`, and a word of a service with no folder is dropped and counted, never
written into another service's log. `scripts/lib_world.sh`, the world settings and
`local/world` retire. The scanner's launch set is the worked services: a plan that names any
other service is refused.

**Captures carry their channel (Data link).** Each capture's sidecar (`CAPTURE.json`, beside
`CAPTURE.wav`, written by ale-engine) carries `service` and `label`: the service and the label of
the channel it was heard on, from the `chan HZ LABEL SERVICE` line of the service plan the engine
was started with (`--service-plan S FILE`). The core takes received traffic's service from the
sidecar's `service`, else from its channel plan's row whose label or name is the sidecar's `label`,
never from the dial in the capture's name (the core's `docs/api.md`, "Received traffic"). A capture
on a dial no service plan holds carries neither, and its traffic has no service. A recording the
scanner ordered (`RECORD`) also carries `record_label`, the label the order gave (the plan's
`record HZ:LABEL`, or `operator`/`operator-LABEL`); with no channel label from a service plan, its
`label` is that label too, as before.

### The scanner's WWV clock block (Data link)

The controller owns the station's CPU-heavy work, so the FT-897D's decodes give way to the
scanner's WWV clock block. While the scanner's status (the driver's poll, answered) says `state`
`wwv`, no park or net decode starts (`decode-deferred`, `why_code=scanner-wwv`), and a decode unit
already running is frozen with `systemctl --user freeze` (the cgroup freezer: nothing is killed).
It is thawed when the status leaves `wwv`, when the scanner stops answering, or after 30 min
(`WWV_HOLD_MAX_S`; a block runs at most 25 min), whichever comes first. gale-rx thaws a decode unit
it froze when it stops, whether it stops cleanly or crashes, and thaws a decode unit left frozen when
it starts itself, so no unit stays frozen across a restart. A freeze that `systemctl` fails or does
not answer in time may still have taken effect, so its unit is thawed at the block's end too. A
failed freeze is tried again every 30 s (`WWV_RETRY_S`) while the block lasts, and a failed thaw
every 30 s until it succeeds or the unit is gone. Each freeze and thaw is logged as
`decode-frozen` or `decode-thawed`, with `decode_unit` and `why_code` (`scanner-wwv`, `block-ended`,
`hold-max`, `decode-ended`, `gale-rx-start`, `gale-rx-stop`, `gale-rx-crash`). Only the decode
waits: recording, a net slot's included, is never held, so no slot is lost. A decode running as gale-rx's child (no
`systemd-run`) is not frozen (`decode-not-frozen`); only its start waits.

Why: on Gangleri on 2026-11-29, park decodes running through two WWV blocks left the block's reader
seconds behind the radio. The scanner then dropped the block's ALE channels by design
(`src/ale_scan.cpp`, "the clock sync comes first"), and the engine heard nothing for about
11 min ("front end silent"). The block keeps its channels. The scanner needs no new field: its
status already carries `state` `wwv` for the whole block.

### The scanner's socket

The scanner keeps its own control socket (`src/control_socket.h`: `status`, `hold`, `release`,
`record`, `plan`, `reload-identity`, `trim`). It is the driver's socket. Only the controller
connects to it. Started with `--control-peer-unit gale-rx.service`, the scanner takes the peer's
pid by `SO_PEERCRED` and accepts it only when the `0::` line of `/proc/<pid>/cgroup` is exactly
`/system.slice/gale-rx.service`, the system manager's group for that unit, which no user can make.
Departure from the SIS check (above): no systemd is asked, because a system unit's group path is
fixed. The launcher passes it when `GALE_CONTROL_PEER_UNIT` is set. It is set once the core
reaches the scanner only through the controller, and the uid check stays under it.

### Requests: the scanner's work (link control and link quality, [4, D.4.2.8.1, D.4.2.8.2])

These replace the core's direct scanner calls: its link monitor's `status` poll and
`reload-identity`, and its `scanner_status`, `scanner_hold`, `scanner_release`, `scanner_record`
and `scanner_plan`. They go on the controller's local socket, `/run/gale-rx/control.sock`, one JSON
object a line, with replies as above (`ok`, and `reason` on a refusal). **None names a radio.** The
controller finds the receiver that scans the channel or plan named. Every reply that concerns a
receiver names it (`radio`). None transmits.

```
{"cmd":"scan_status"}
-> {"ok":true,
    "receivers":[{"radio":"rsp2","driver":"ale-scan","reachable":true,"why":"",
                  "polled_at":"...Z","last_ok_at":"...Z",
                  "services":["S", ...],
                  "scanner":{ ...the scanner's own status reply, labels only... } | null}],
    "services":{"S":{"worked":true,"on":true,"scanned":true,"why":""}, ...}}
```

- `scanner` is the scanner's `status` reply, polled every 2 s, passed on with every field the
  core reads today (`state`, `plan`, `windows`, `window`, `channels`, `channel_labels`,
  `channel_count`, `hold`, `order_pending`, `plan_pending`, `engine`, `clock`, `last_wwv_unix`,
  `cycle_s`, `cycle_long`, `trim_available`, `trim_active`, `trim_channels`, `own`, `listen_only`,
  `own_error`, `links`, ...). Per service (Data link), keyed by the service names of the plan the
  scanner runs: `service_channels` (each service's channels in the plan) and
  `service_auto_channels` (those marked `auto`). The amateur-only `amateur_channels` and
  `amateur_auto_channels` are gone. Every field holding a frequency (`channels_khz`, `khz`) is removed
  first: no frequency crosses the interface to the core. `channel_services` gives each window
  channel's service, and `channel_worlds` carries the same for one release. While the scanner
  does not answer, `reachable` is false, `why` says why, and the last good reply stays with
  `"stale":true`.
- `services` gives each service with a table: `worked` (its table), `on` (the operator's list),
  `scanned` (its channels are in the plan the scanner runs now), and `why` when on and not
  scanned.
- The core's link state (`gate`, `clock`, `stations` from `links`) is read from this reply.

```
{"cmd":"scan_hold","plan":"<NAME>","window":3,"seconds":600}
{"cmd":"scan_hold","channel":"<LABEL>","service":"S","seconds":600}
-> {"ok":true,"radio":"rsp2","order":"hold","window":3,"seconds":600}
{"cmd":"scan_release"}                         every receiver held
{"cmd":"scan_release","plan":"<NAME>"}         the receiver running that plan
-> {"ok":true,"released":["rsp2"]}
{"cmd":"scan_record","channel":"<LABEL>","service":"S","seconds":300}
-> {"ok":true,"radio":"rsp2","order":"record","channel":"<LABEL>","seconds":300}
{"cmd":"scan_trim","service":"S","on":true}
-> {"ok":true,"radio":"rsp2","service":"S","trim_active":true}
{"cmd":"scan_identity","service":"S"}
-> {"ok":true,"radio":"rsp2","service":"S","own":["..."],"listen_only":false,"own_error":null}
{"cmd":"services_on","on":["S", ...]}
-> {"ok":true,"on":["S", ...],"scanned":["S", ...],"radio":"rsp2","plan":"<NAME>","why":""}
```

- **`scan_hold`** names the window by the plan the receiver runs (`plan`, as `scan_status` shows
  it) and its 1-based `window`, or by a channel's label and service. A `plan` that is no longer the
  receiver's is refused: "plan <NAME> is not scanned now". This catches a hold aimed at a window
  of a plan that has since changed. `seconds` is above 0 and at most 900, default 600.
- **`scan_record`** holds the window that holds the channel and has the engine record it. The
  channel must be a row of the channel table of service S, and S must be scanned now.
- **`scan_trim`**: the trim belongs to the service's table. `receive.trim` `auto_only` scans only
  the channels of S marked `auto` in its scan plan. Other services' channels, `record` and `voice`
  lines and net slots are not touched. Refused for a service whose `trim` is null: "service S has
  no trim". The setting is kept per service in `<station-dir>/local/scan/trim-<S>`, and a rebuilt
  plan keeps it.
- **`scan_identity`**: the scanner reads the service's `keying.identity_file` again (the core's
  `identity_set` then asks this, in place of `reload-identity`).
- **`services_on`** (Data link layer) is the controller's own request, answered whether or not a
  scanner is fitted: the controller does not hand it to the scanner's driver. It checks the list,
  writes `<station-dir>/local/scan/services-on`, and the receive schedule of every CAT radio (the
  FT-897D, the 857Draws unit) follows that list from the next tick: a net or a park of a service
  that is off is not tuned. Only the rescan is the scanner's. With no row driven by `ale-scan`
  there is none: the reply is `ok` with `scanned` empty, `radio` and `plan` null, and `why`
  "no scanner is fitted to this station: the list is kept and the receive schedule follows it". The
  reply has the same fields as below, so the core relays it unchanged. With one or more scanner
  rows the rescan is ordered as below.
  The list also sets the receive dial of a station with no schedule (a service whose
  `schedule_source` is null). The park of every CAT radio is the `receive.park_channel` of the
  first service on that has one, taken through the channel table of record: services with a
  schedule come first, then the rest, each in name order. The controller tunes the radio there at
  the next tick, and again when the list changes the answer, with no claim and no schedule slot
  needed. A claim holds the radio as before and the tune is deferred until it ends. This is the
  channel a send falls back to (`send_channel`, below), so a station that sends and a station that
  receives meet on it. It replaces the whole list. When the scanner does not answer, the list is kept and
  the reply is `ok` with `scanned` empty and `why` saying so: the launcher builds the same scan set
  from it when the scanner starts. The core says the list at its own start, which may come before
  the scanner's. Every name must have a table. A service whose table
  says `worked: false` is refused: "service S is not worked on this station (its table)". The reply
  says what the scanner runs once the order is taken. The order is taken between visits, so
  `scan_status` may show `order_pending` meanwhile.
- **`scanner_plan` retires.** The scan set comes from the tables and the operator's list. A plan
  name from the kiosk is refused by the core with "the scan plan comes from the service tables".
- Refusals name the rule: "no table for service `S`", "channel `<LABEL>` is not an S channel",
  "service S is not scanned now", "no receiver scans plan <NAME>", "no receiver on this station
  scans service S", "the scanner did not answer (<why>)", and the scanner's own refusal as it gave
  it.
- `world` is accepted in place of `service` for one release (`docs/services.md`, the loader's
  rule 5).

**Link quality.** The scanner's words carry their service, and the LQA database keeps each row
under its service (`tools/lqa_db.py`). Every reader asks for one service's rows. A row from before
services is tagged once, by copying the database first and then tagging the copy: a row's channel
is its service's when the channel table of record has that dial in one service only. A row it
cannot place is left untagged and named in the count, never guessed.

## The interface to the networking controller

The interface is the one [4, D.4.2.8] describes, in its three parts: link control, link quality
reporting and network messages. 141B leaves "the specifics of this interface ... not yet fully
standardized" [4, D.4.2.8]. It is the Data link's upper edge.

**SIS is the only link from the core** (decision D11, "lean SIS now" [1]). The core sends network
messages over STANAG 5066 Annex A (SIS), with no field added to it. On the local socket the core
only reads `status` and sends `grant` and `revoke` (network management), asks for the steps on
the screen (`steps`, `step_prepare`, `step`, `step_cancel`, "Local requests: the steps"), asks for
the scanner's work (`scan_status`, `scan_hold`, `scan_release`, `scan_record`, `scan_trim`,
`scan_identity` and `services_on`, "The scanner", above), and reads and reloads the channel
table of record (`channels`, `channels_reload`, "The channel table", above), and places the
operator's ALE call (`claim` with `to`, and its `release`; "ALE link control", below). Every other
local request belongs to station tools and gale-key.

The controller's SIS layouts are from STANAG 5066 Annex A [8], cited by section in
`tools/sis.py`. The MTU of 2048 is Annex A's for a general-purpose node [8, A.2.1.3], as Koski,
Nieto and Stringer give it [7].

**The controller serves SIS itself.** s5066-node is not in the path: a 5066 node gives ARQ, with
the data rate adapted to the channel, over the modem [7], and a one-way 110A burst has no use for
either. In the path it would also be a second program between the core and the controller [1,
rule "One controller"]. The controller's codec (`tools/sis.py`) is written from Annex A, cut down
to the primitives below. Its tests check it byte for byte against the vectors of our C++ codec,
`src/s5066_sis.h` (`tests/s5066_sis_test.cpp`).

**One SIS listener per service, and only the core's unit may connect.** The controller serves
SIS on one Unix socket per service table with `transmit` true, `/run/gale-rx/sis-<service>.sock`,
and takes a message's service from the socket its client connected to. On each, it takes the
peer's pid by `SO_PEERCRED` and accepts the connection only when the peer's control group is the
core's unit's, the whole path and exactly. The peer's is read from the `0::` line of
`/proc/<pid>/cgroup` and from no other line. The unit's is asked of systemd for `core-unit`
(`systemctl show -p LoadState -p ControlGroup`): of the system manager first, and of the user's
manager only when the system manager has no unit of that name. A path that only ends in the
unit's name is refused: `systemd-run --user --unit=<core-unit>` makes one, and so does any
directory a user makes below its own control group. For the same reason a unit the system manager
has, running or not, is never looked for in the user's manager.

A unit has no control group until it runs, and the core may start after the controller. Until
systemd gives one, every SIS client is refused, `status.sis.why` says why, and the controller asks
again every 10 s. Once it has the path it keeps it until it stops, and never asks again. With no
`core-unit`, or a name that is not `NAME.service`, every client is refused too. Where the core is
a user unit, another process of that user can stop it and start a unit of its name: there the
check guards against mistakes only, as gale-key's does [2].
Departure: SIS framing is unchanged, and only the transport is local. Our node and the core's 5066
client use TCP on 127.0.0.1:5066 [6], but a TCP peer has no `SO_PEERCRED`. The core's 5066 client
gains a socket-path setting.

The local socket is `/run/gale-rx/control.sock`, in a directory that belongs to the station user
(0700). The socket itself is 0600. A client sends one JSON object on one line and gets one line
back. Every reply has `ok`, and a refusal adds `ok: false` and `reason`. No frequency and no
channel number crosses the interface to the core. Each request accepts `world` in place of
`service` for one release (`docs/services.md`, "The loader", rule 5).

### 1. Link control [4, D.4.2.8.1]

The networking controller asks for a radio, and for a link to a destination named by its
link-level address. It asks for their release. The controller reports success or failure, which
radio, and who is linked. These are local requests, because SIS as we have it carries no link
request [5]. A send's claim is the controller's own (send sequence, step 2). The core claims
only for the operator's ALE call ("ALE link control", below). `claim` and `release` also serve
bench steps and station tools.

```
{"cmd":"claim","owner":"core","service":"S","kind":"operator"|"automatic"|"receive","hold_s":60,
 "to":"<ADDRESS>","channel":"<LABEL>"}
-> {"ok":true,"claim":"C-1a2b","granted":true,"radio":"ft897d","linked":[]}
-> {"ok":true,"claim":"C-1a2b","granted":false,"radio":"ft897d","linked":[],"waiting":"<why>","position":2}
{"cmd":"release","claim":"C-1a2b"} -> {"ok":true,"released":true}
{"cmd":"status"} -> below
```

- `to` and `channel` are optional requirements. `to` is the link-level address. No artifact of
  the link controller, such as `@` padding, is asked of the core. `channel` is a label the
  operator picked. The controller chooses and sets the channel itself.
- The claim's priority is the service table's `priority.operator` or `priority.automatic`, or for
  kind `receive` its `priority.radio`, the column the receive schedule competes at. A receive claim
  takes a radio that receives (above) and keys nothing; its service need not transmit. A claim
  that cannot be granted yet waits in line, and `status` says why. `position` is its place
  in its radio's line when it was answered.
- `hold_s` is capped by `claim-max-s` (120 s). A claim held past it is released and logged. A claim that holds an
  ALE link is not: its link ends it ("How long a link lives", below).
- `linked` lists the stations linked. It stays empty until a link controller that makes ALE links
  (ale-link) is in the path. In stage 1 the controller holds the radio and keys a burst. It makes
  no ALE link.
- On `release` the radio returns to the schedule (send sequence, steps 9 and 10). Releasing a
  claim whose send is under way answers `"released": false`, and the claim is released when the
  send ends.
- Refusals: "no table for service `S`", "kind is operator, automatic or receive", "S does not
  transmit on this station" (for a send's kinds), "hold_s is 1 to
  claim-max-s (120)", "channel `<LABEL>` is not in the channel table", "channel `<LABEL>` is not an
  S channel", "claim C is not held", and, when no radio can do it, the reason ("no radio on this
  station can key that channel", "... can receive that channel").

`status` reports where each radio is, by label and service, and why a send waits or is refused:

```
{"ok":true,
 "radios":[{"radio":"ft897d","transmit":true,"radioChannel":"<LABEL>","service":"S","since":"...Z",
            "source":"schedule"|"park"|"claim","radioMode":"USB"|null,"radioKeyed":false,
            "claim":{"claim":"C-1a2b","owner":"core","service":"S","kind":"operator","priority":60,
                     "since":"...Z","keyed":false} | null,
            "schedule":{"service":"S","deferred":false,"why":""}},
           {"radio":"rsp2","transmit":false,"radioChannel":null,"service":null,"radioMode":null,"radioKeyed":false,
            "claim":null,"driver":"ale-scan","services":["S", ...],"why":"driven by ale-scan: ..."}],
 "waiting":[{"send":"K-3c4d","radio":"ft897d","service":"S","channel":"<LABEL>","priority":20,"why":"<why>"}],
 "send_channel":{"S":"<LABEL>" | null, ...},
 "last":[{"send":"K-3c4d","sha256":"<hex>","service":"S","channel":"<LABEL>",
          "result":"keyed"|"refused"|"unknown","why":""}, ...],
 "services":["S", ...],
 "sis":{"sockets":["S", ...],"why":""}}
```

The `grants` array reports active standing grants as `{service, mode}`
rows, using the same service and mode as the grant request. This is a view
of the controller's current grants. It is empty after EMCON revokes the
grants. Clearing EMCON does not restore them. Controllers predating this
field omit it.

`keyer` is gale-key's own state, from the last status poll (every 2 s): `{"state", "ready",
"why_not"}`. `state` is `answering`, `not answering` or `not known` (not asked yet). An answer of
this controller says nothing about gale-key: read this field. A station with no radio, or with its
transmitter on a Raspberry Pi, has no `keyer`. Controllers predating this field omit it.

A row driven by `ale-scan` also carries `services`, the services that scanner scans now. A row
driven by `gale-rx` (a second receiver) or `draws-unit` carries `driver` and `why` and no `services`:
it scans nothing.

`why` is a sentence the kiosk can show, for example "the radio is claimed by a S operator claim
(priority 60)", "waiting for the S schedule slot to end (priority 80)", or "refused: channel
`<LABEL>`: passband outside the data segments of service S". The core passes each radio's
`radioChannel` and `service` on as its `radio_channel`. It no longer keeps a label it was told.
`radioMode` is the mode the radio itself reported when the controller last tuned it: the
controller sets the mode, reads it back by CAT on every tune, and keeps the read-back value, never
the one it asked for (they match, or CAT stops: CAT-DESYNC). It is null where no mode was read:
a row with no CAT (the RSP2, driven by ale-scan), a CAT radio before its first tune, and a CAT
radio whose CAT was dropped, which also clears `radioChannel`. It is a mode name, never a dial.
`last` holds the last 20 sends, newest first, each under its message's sha256. A `why` too long
for SIS's reason codes is read from it (part 3). `result` is `unknown` while gale-key has the
order and has not answered. Its result file then decides the SIS answer. `sis.sockets` lists the
services whose SIS socket is open. `sis.why` is empty while the core is served. Otherwise it says
why every SIS client is refused, for example "core-unit `<UNIT>` is not running: it has no control
group yet", or why no socket is open.

### 2. Link quality reporting [4, D.4.2.8.2]

The core's stations heard are the networking controller's connectivity data. Link quality
reports feed it, and they would feed a path quality matrix [4, D.4.2.1.2] (Level 3, parked). A
report names the station, its link-level address, the service, the radio, the quality (for
example SINAD) and the time. It never carries a channel number or a frequency. On this station
the scanner (ale-scan, ale-engine), the RSP2's driver, makes these reports. The core reads them
from `scan_status` (`links`) and the LQA database, each under its service ("The scanner", above).
No new report format is added in stage 2.

### 3. Network messages [4, D.4.2.8.3]

D.4.2.8.3 sends a message down in two parts: the network message, which the link controller
handles transparently, and control information naming the addressee and "other requirements for
the transmission". Here the network message is one `S_UNIDATA_REQUEST`: the U_PDU is the core's
frame, whole, and the controller never opens it. The control information is what SIS already
carries, and nothing more:

| SIS | Here |
|---|---|
| bound SAP | **The client application**, with its Annex F meaning. Annex F Table F-1 assigns 0 to 9 (3 is HMTP, 5 is the operator orderwire), reserves 10 and 11 "for future assignment", and leaves 12 to 15 "available for arbitrary use" [9, table F-1]. The core's frames are none of the assigned protocols, so the core's operator sender binds 13 (`sap-operator`) and its automatic sender (routing, machine answers, ACKs) binds 14 (`sap-automatic`), each on its own connection to the service's socket. Any other SAP is rejected with reason 2 (invalid SAP), and a SAP already bound on that socket with reason 3. A second bind on a bound connection is rejected with reason 0: a client changes its bind only by unbinding first [8, A.2.2.3]. The SAP is not the service: once a 5066 node carries traffic, it goes on the air in the S_PDU. `S_BIND_ACCEPTED` gives the MTU, 2048. A U_PDU from a connection not yet bound is rejected with reason 0 |
| U_PDU | One frame per outgoing request. It becomes one burst (below). A request larger than 2048 U_PDU bytes is rejected with reason 4 |
| destination address | The all-stations address, unread. Stage 1 makes no link, so it needs no link-level addressee: a 110A burst is heard by every station on the channel, and the frame's header names the addressee, as on every path today. 28 bits cannot carry an ALE address. The ALE link brings its own address map into the link controller, as s5066-node's `ale_peer` does [5] |
| priority | The core's 5066 mapping from precedence (Z 15, O 10, P 5, R 0) [6]. It orders waiting sends of equal table priority. The table decides the claim (Priority, below) |
| TTL | How long the controller may hold the message before its key starts, in units of 2 s [8, A.2.2.20, figure A-20]. Once it passes, the message is rejected with reason 1. A key under way is never cut. A TTL of 0 has no limit of its own [8, A.2.1.6], so `send-wait-s` bounds the wait |
| transmission mode, delivery confirmation | Non-ARQ (mode 2) on every U_PDU, with no delivery confirmation asked. The burst path has no ARQ and no far node. A request in another mode is rejected with reason 0 |
| `S_UNIDATA_REQUEST_CONFIRM` | ARQ delivery confirmed by the far SIS client (Edition 3 Annex A §A.2.1.7 and Figure A-43(a)). The core marks the message delivered. |
| `S_MANAGEMENT_MSG_INDICATION`, appliance message type 1 | Local non-ARQ transmission complete. The body echoes the U_PDU, which identifies the request on the bound socket. The core marks the message sent. Annex A §A.2.2.19 permits implementation-dependent management message types and bodies. |
| `S_UNIDATA_REQUEST_REJECTED` | Not keyed. Reason 4 or 1 as above, otherwise 0. The sentence is in `status.last`, under the U_PDU's sha256. The confirm and the reject carry a copy of the U_PDU (of an oversized one, its first 2048 bytes) [8, A.2.1.7, A.2.1.8] |
| `S_UNBIND_REQUEST`, or the connection closes | Every message held and not yet keyed is dropped. A key under way runs to its end and is logged |
| `S_KEEP_ALIVE` | Answered with `S_KEEP_ALIVE` |

**The controller never waits on a SIS client.** SIS is served from the controller's one loop,
beside the recording, so its sockets are non-blocking. An answer the client's socket does not take
at once is held for that connection and written when the socket can take it. A connection with
more than 64 KiB of answers held (some thirty of the largest) is not being read: the controller
closes it, and what it held for that client goes the way of any closed connection (the row
above).

- **The channel is the controller's choice** [4, D.4.2.8.2]. It is the radio's current channel
  when that channel belongs to the message's service. Otherwise it is the service's
  `receive.park_channel` (`docs/services.md`). With neither, the message is rejected: "no channel
  for service S". `status.send_channel` gives the choice per service as it stands now. The core
  shows it on the y question, and reads it again just before it submits. If it differs from
  what the y showed, the core does not submit, and asks the y again with the new channel. The
  window left is the milliseconds between that read and the message's arrival. The channel the
  key goes on is still checked against the table (send sequence, step 1), and `status.last`
  names it.
- **Operator or automatic, by SAP.** A message on SAP 13 is the operator's send, made after the
  y: `priority.operator`, kind `air`. A message on SAP 14 is control automatic: it gets
  `priority.automatic` and the `auto_segments_hz` check, and gale-key gets an order of kind
  standing. The core holds the grant through `grant` and `revoke` on the local socket, and
  gale-key keeps the standing-grant gate. Nothing is loosened. Until stage 5, only MARS has
  automatic modes for messages. Amateur lists one automatic mode, `ale`, which covers only the
  answer to an ALE call to the station's own address and never a message ("The called station's
  answer", above).
- **The mode of an automatic send.** Stage 5 binds the standing mode
  to the submission using the existing local `sis_payload_mode` request.
  A net call-up can also bind `required_channel` to its non-ARQ submission.
  The controller selects its channel as usual and refuses the submission if the
  selected label differs from that requirement.
  The core names the message's recipient in `recipient` with every submission, and the reply repeats it.
  While a 5066 link is up, an operator's message goes on that link with ARQ. The link reaches one
  station, so a message for another station, for all stations or with no recipient is refused
  before anything is keyed. The controller knows the linked station only by its addresses in the
  service's 5066 peer map. A message for the linked station under a call that is not in that map is
  refused too, and the reason says that the station does not know the call as an address of the
  linked station. The controller does not guess a match. The operator ends the link, then sends the
  message again.
  For SAP 14 the request also carries `standing` (`machine`, `routing` or
  `auto_qsl`). The binding is to the submitting process, service, SAP,
  connection and U_PDU digest. SAP 13 does not carry a standing mode.
  An automatic submission with an absent or mismatched binding, or without
  the grant for its exact service and mode, is refused before claiming a
  radio. `ale` remains exclusively a grant for link-control replies.
  The service table's automatic priority applies to the claim. The
  controller uses the same standing mode for ARQ data and retransmissions.
  The node distinguishes automatic data by SAP, so the controller refuses a
  second automatic mode while an earlier mode is pending on that service's
  ARQ link. The wire framing stays the same.
- **The ID.** Each order to gale-key is marked `final`, so the station ID
  goes out on every send whose service needs one: never fewer IDs than today. The dummy load and
  on air are still told apart by gale-key's root-held approvals. The bench and first-on-air steps
  do not come through SIS: they are local requests from the core ("Local requests: the steps").
- **The confirm comes after the key.** SIS gives one answer per request, so that answer is the
  result. Nothing waits on a reply that comes only when a burst ends, which is the lesson of core
  `src/gale_key.h:49`, `src/gale_key.cpp:91-93` (5 s allowed, a 7 s burst). The core's 5066 client
  waits for its send result until the time to live plus 30 s [6]. A burst keyed just before the
  connection drops is the one case sent twice. The far station's duplicate check covers it
  (Transport).
- **Received messages.** A radio with a live decoder (`docs/live-110a.md`, the 857Draws unit
  today) gives each burst to the controller, which sends it to the core as one
  `S_UNIDATA_INDICATION` on the SIS socket of the radio's current service, and keeps its details in
  `status.heard` (below). Other radios still reach the core through the scanner and the modems'
  captures. Neither carries the sender's link-layer address that D.4.2.8.3 asks for [4]: a bare
  burst has none. Departure until a 5066 node receives (D5).

**The burst (Physical).** For each accepted message the controller runs gale-tx on the U_PDU,
`--waveform 110a --mode <waveform-mode>` (gale-rx.conf, default `600S`) [2], with m110a_tx_file as
its backend. The WAV goes to gale-key's outbox, which on the stations is the RAM outbox `/run/greybeard/tx`
(issue #98; `docs/gale-tx.md`, "Outgoing audio in RAM"). The installer's default is still the controller's spool,
`/var/lib/gale-rx/outbox`. On a radio head (Har) the WAV goes to gale-rx.conf's `unit-spool`, `/run/greybeard/tx/unit-tx`
on Har. This moves the gale-tx run and its mode setting from the core (core
`src/greybeard_modem.cpp:130-215`, `--tx-mode`). A burst gale-tx cannot build is rejected with
reason 0. The Appendix A modem (`m110_lan`) is not in stage 1. One setting is enough, because each
service's `waveforms` is `["110a"]` until stage 4.

*Until 2026-11-27 this table quoted Annex F Table F-1 through the Wireshark dissector [5]: 0 to 12
assigned and 13 to 15 for arbitrary use. Corrected the same day from Annex F v1.2 itself [9]: 0 to 9
assigned, 10 and 11 reserved, 12 to 15 for arbitrary use. SAPs 13 and 14 are inside both ranges,
so nothing else changed.*

*Until 2026-11-27 (D11) the service was the bound SAP, one per service, with `sap` and
`sap_automatic` columns in the service tables. Superseded the same day: a SAP names the client
application (Annex F) and goes on the air once a 5066 node carries traffic, so the service moved
to the socket.*

*Until 2026-11-27 (D11, "lean SIS now") this section also carried a control part on the local
socket (`prepare`, `key` and `cancel`, naming the message by its sha256, with the gale-key token
bound to the burst), and an MTU of 16384. Superseded by SIS alone and the 2048-byte MTU [7]. The
old text is in this file's git history.*

### Heard: the details of each burst sent up [4, D.4.2.8, D.4.2.8.3]

The SIS payload send path selects Appendix D for `D<wid><U|S|M|L>` modes in the
service table. The live decoder starts `m110_lan --rx-110d`, which gives both
receivers the same PCM. Appendix D identifies the WID and interleaver from its
checksummed preamble. A complete burst with an EOM appears in `events.jsonl`
and follows the live SIS payload path with its `D` mode in `status.heard`.
Appendix D uses the modem's decode verdict and EOM. The existing live
re-encode content check covers 110A.

Rebuild the checkout's `m110_lan` used by the live unit before deploying this
version of the live decoder. The controller installer builds `m110d_tx` for
gale-tx.

On received traffic, D.4.2.8.3 says only this: "Received messages delivered by link controllers
to an HFNC shall be accompanied by the link layer address of the sender of the message" [4]. It
says nothing of the channel, the radio or the modem. Every `heard` field beyond the sender is an
extension, under D.4.2.8's own words: "Because of the wide range of implementations possible, the
specifics of this interface are not yet fully standardized" [4].

The message goes up as `S_UNIDATA_INDICATION` (above), whose fields carry no data rate, interleave
or channel [8, A.2.1.9]. Those details go in the controller's `status` reply, on the control
socket, as `heard`: the last 20 bursts sent up, newest first. The core matches an entry to its
indication by the U_PDU's sha256.

```
"heard": [{"seq": N, "boot": "<id>", "sha256": "<64 hex of the U_PDU>", "bytes": N,
           "service": "S", "channel": "<LABEL>" | null, "radio": "<radio table name>",
           "waveform": "110A", "mode": "600S", "rate_bps": 600, "interleave": "S" | "L",
           "quality_db": X | null, "carrier_utc": "…Z", "last_data_utc": "…Z",
           "no_carrier_utc": "…Z", "time_basis": "rtcp", "delivered": N,
           "check": {"state": "good", "verified": N, "bytes": N, "why": "…"}}, …]
```

| Field | What it is |
|---|---|
| `seq` | Counts from 1 within one run of gale-rx |
| `boot` | 16 hex digits, new at each start of gale-rx (`new_heard`). An entry is named by `boot` and `seq` together |
| `sha256`, `bytes` | Of the U_PDU sent up, the burst's bytes whole. No payload is in `status` |
| `voice` | Optional candidate speech profile and duration in seconds. Requires a complete live decode in the matching waveform and a profile listed by the receiving service. |
| `service` | The service whose SIS socket carried the indication: the radio's current channel's |
| `channel` | The radio's current channel by its label, as `status.radios` names it (`radio_at`). Never a frequency. `null` when it has none |
| `radio` | The radio table's name for the radio that heard it |
| `waveform` | `110A`, `110B-AppC` or `110D` |
| `rate_bps` | Rx rate from Carrier Detect (110D Appendix A, A.5.1.1.8) for 110A and 110D, or the decoded mode header for Appendix C |
| `interleave` | For 110A, the blocking factor over the rate from Carrier Detect gives `S` at 0.6 s and `L` at 4.8 s. For 110D, the preamble gives `U`, `S`, `M` or `L`. For Appendix C it gives `US`, `VS`, `S`, `M`, `L` or `VL`. |
| `mode` | gale-tx mode such as `600S` for 110A, `C3200L` for Appendix C or `D7S` for 110D. `null` with no mode. |
| `quality_db` | The modem's quality figure. For Appendix C this is the lowest reported block SNR in dB. |
| `carrier_utc`, `last_data_utc`, `no_carrier_utc` | ISO UTC with milliseconds, by the radio head's clock through RTCP sender reports. Appendix C uses the decoded burst offsets. For the Appendix A events the latest sample fed supplies an upper bound where the modem has no exact position (`docs/live-110a.md`, "Sample time"). `null` before the first sender report |
| `time_basis` | `rtcp` when the times come from sender reports; `null` with no time |
| `delivered` | How many SIS clients the indication was written to: 1 when the core's operator SAP is bound, 0 when not |

| `check` | The content check of a live burst. See below. An older gale-rx sends none |

**The content check.** The burst goes to the core first. The check runs after it. At first `state`
is `waiting` for a 110A burst and `none` for the other waveforms. When the check's record arrives,
gale-rx changes `check` on the same entry and writes the `checked` line (`docs/rx-events.md`).

| `state` | Meaning |
|---|---|
| `waiting` | The check has not ended |
| `good` | The check verified every byte |
| `wrong` | A checked block does not fit the signal |
| `part` | The check ran. It verified only `verified` of `bytes` bytes, which can be none |
| `other` | The check decoded other bytes than the live receiver |
| `none` | The check was not possible |

`verified` and `bytes` are present for `good` and `part`. `why` gives the reason in plain words.
The core reads the result from `status`. A result that arrives after the entry leaves the list of 20
does not get to the core, and the core then shows no result.

**The order.** The entry is written to `heard` first, then the indication is sent, then
`delivered` is set to its result. A core that reads `status` when the indication arrives finds the
entry there. The indication never waits on the entry or on a `status` read. A burst not sent up
(heard while keyed, no service, no SIS socket, over the indication capacity) gets no entry. Its line is in the
log as `live-burst`.

**Receive admission.** An explicit modem refusal, malformed bytes, or the station's
own transmission cannot deliver a U_PDU. Only 110A currently offers bursts to
`arq_ctl.heard_burst` on the active 5066 link. Consumed and withheld D_PDUs stop
there. Other 110A data, complete Appendix C and complete Appendix D bursts go to
the service's SIS socket as one indication per burst. Appendix C and D require a true
`complete` flag even if a sender mistakenly labels a prefix accepted. Current
senders omit `eom`. If supplied alongside `complete`, it must also indicate the
end of the message (boolean true or integer 1). The 110A
Appendix A feed retains its existing prefix and voice behavior. The scanner
and live paths reserve 110A bursts starting with the 5066 sync for the link
node. At an interior sync, check the header length and CRC as Link's deframer
does. This works even without the optional node module. A missing trailer or
bad segment CRC cannot authorize raw delivery to an application. The scanner keeps withheld bytes as evidence.

[STANAG 5066 v1.2, Annex A, A.2.1.3(4–7)](http://www.n2ckh.com/MARS_ALE_FORUM/S5066AnnexA_v1_2.pdf#page=7)
sets the general-purpose request MTU at 2048 bytes. U_PDUs received by radio
shall “be delivered to clients regardless of size”. A.2.1.9(1,3) sends an
indication to the client bound at the destination SAP. For modes 1 and 2 the
A.2.2.21 encoding takes 13 bytes of the 65535-byte primitive, leaving 65522
bytes per indication. The same limit applies to this controller's bare-burst
convention. Refuse an unrepresentable burst whole and retain the diagnostics.
Older Link servers lack `MAX_INDICATION_UPDU` and can accept only 2048 bytes.
Upgrade Link with Station to remove that receive limitation.

A SIS payload send selected with a `C<rate><interleaver>` mode renders through
`gale-tx --waveform 110b-appc`. For receive, live-110a gives the same 48 kHz
PCM stream to m110_lan and an independent `appc_rx --stream-48k` subprocess.
Select the binary with `--appc-rx` or `GALE_APPC_RX`. Its default is
`~/.local/lib/greybeard-ale/rx-sched/bin/appc_rx`. Clean Appendix C bursts
with EOM and payload bytes take the live feed to SIS. Sample offsets use RTCP
when available. Check `events.jsonl` for `appc-unavailable`, `appc-error` and
`appc-drop` even when live-110a is active.

**Departures.**
- The times are upper bounds, not the sample times of the events themselves, until the modem
  reports where in the samples a burst starts and ends (D5).
- `channel` names a channel to the networking controller. D.4.2.8.2 keeps channel numbers out of
  link quality reports [4]. This is not a link quality report but a received message's details, and
  the label is the channel table's name, never a frequency or a channel number.
- D.4.2.8.3's one requirement, the link layer address of the sender, is not met: a bare 110A
  burst carries none. The other fields are the extension above, not D.4.2.8.3's.

For a heard entry with a voice profile, the core may request
`voice_audio {service, boot, seq, from_sample, max_samples}` on the same
local controller socket. The request must come from the core's unit. The
service, boot and sequence must match a retained live voice entry. Audio
is signed 16-bit little-endian mono PCM, returned as base64 `pcm`, with
`rate`, `channels`, `seconds`, `next_sample` and `done`. A reply carries
at most 16,000 samples. Speech decoding runs outside the radio loop, at
most one decode per controller at a time. Only the bounded live history
is retained, and its audio expires when the controller restarts.

### Network management: grant, revoke

`grant` and `revoke` go to gale-key unchanged [2], with `service` in place of `world`. The core
sends them when the operator turns a standing mode on or off, and submits that mode's sends on
SAP 14 of the service's socket. A grant carries the token of gale-key's standing prepare, so
`prepare` with kind `standing:MODE` stays on the local socket, passed to gale-key as it is. Every
other `prepare` is refused. Radio silence, the
standard's name for EMCON in its station status codes [4, D.5.2.7, table D-IX], is network
management. gale-key reads it from the core.

A request gale-key must answer is answered from a thread that waits for gale-key, because
gale-key serves one request at a time and may be keying. The controller's loop, and the
recording, never wait on it.

### Local requests: tune, radio

These are not offered to the networking controller.

- `{"cmd":"tune","claim":"C-1a2b","service":"S","channel":"<LABEL>"}` moves the radio under a
  claim, for station tools and bench steps (gale-term, the installer's bench check). It is
  Data link (channel selection), set in Physical: frequency, then mode DIG, then frequency
  again, and both read back (`tools/gale_rx.py`, `Runner.tune`). The controller then tells the
  tuner daemon the channel. Refusals: "tune needs a claim", "claim C is a T claim, not S",
  "channel `<LABEL>` is not in the channel table", "channel `<LABEL>` is a T channel, not S",
  "channel `<LABEL>` is not a USB channel", "CAT is not open", "read back differs". Under a
  claim on another radio the controller drives by CAT (a receiver), `tune` sets that radio
  through its own driver and reads it back. It stays on that channel when the claim ends: it
  has no schedule of its own yet.
- `{"cmd":"radio"}` is the read-only request, kept for gale-key alone. gale-key asks it at its
  gates, on every prepare and key, for the channel's label, service, dial and mode, and again just
  before PTT on ("What gale-key keeps"). It answers from a fresh
  CAT read, with the channel, service and claim the controller put the radio there for:
  `{"ok":true,"dial_hz":0,"mode":"DIG","radio":"ft897d","channel":"<LABEL>","service":"S","claim":"C-1a2b"}`
  (`dial_hz` is a placeholder here). It is the only reply that carries a frequency, and it stays
  below the interface.

### Local requests: audio, audio_set

The sound card of each radio and its levels (issues #122 and #123; `docs/audio-setup.md`). `{"cmd":"audio"}` is read only
and open to the station user: it answers `{"ok":true,"radios":[...]}`, one row per radio of the table, with the card read from
the live system, `kind`, `where`, `source`, `stream`, `ok`, `why`, `differs`, and `capture` and `playback`, each
`{control, percent, muted, balanced, controls, held}` or `null`. `{"cmd":"audio_set","radio":R,"direction":"capture"|"playback",
"percent":N[,"control":C]}` sets one control and answers `{"ok":true,"radio","direction","control","percent","card"}` from what
the card read back. It is taken only from the core's unit (the check of the steps), refused while a claim on the radio is
keyed, and kept in `audio-levels.json` in the private directory and set again at start. Both run in a thread: a radio head's
card is read over the unit's ssh. Neither carries a frequency or a call.

### Local requests: the steps (Network management, with Data link)

The bench, confirm-dummy-load, confirm-PTT and first-on-air steps are on the kiosk's screen
(Alex, 2026-11-29, roadmap section 7 stage 3 item 3 [1]; gale-key's side is [2, "The steps on the
screen"]). The core asks for them here, for an operator's act on that screen and for nothing else,
and the controller carries each down to gale-key. Two named programs take a step through the core's
API as the kiosk does, each run by hand: `--fresh`'s DUMMY LOAD (Alex, 2026-11-30) and the LDG tune
walk's `bench` step (Alex, 2026-12-03; `docs/ldg-tuner.md`, "The tune walk"). The controller sees
the core's request either way, and its gates do not change. A step that keys runs under a claim of the
controller's own, as a send does. These are local requests, not SIS: a step is not a network
message.

**Only the core's unit.** `step_prepare`, `step` and `step_cancel` are taken only from a peer
whose control group is the core's unit's, the very check of the SIS sockets ("One SIS listener per
service", above): the peer's pid by `SO_PEERCRED`, the `0::` line of its `/proc/<pid>/cgroup`,
whole and exactly. Until the controller has the core's control group, every step is refused, with
the reason `status.sis.why` gives. `steps` is read only and open to the station user, as `status`
is.

```
{"cmd":"steps"}
-> gale-key's steps reply [2], with "held": {"step":"bench","claim":"C-1a2b","service":"S",
                                             "channel":"<LABEL>","left_s":95} | null
{"cmd":"step_prepare","step":"dummy_load"|"dummy_load_clear"|"ptt_line"|"ptt_line_clear"}
{"cmd":"step_prepare","step":"bench"|"first_on_air","service":"S"[,"channel":"<LABEL>"]}
-> {"ok":true,"step":"bench","token":"...","expires_s":120,"question":"...","phrase":"y",
    "confirm":{"kind":"bench","service":"S","channel":"<LABEL>","ptt":"rts","tone_hz":1000,"tone_s":5}}
{"cmd":"step","step":"...","token":"...","phrase":"<the typed answer>"}
-> dummy_load, ptt_line: {"ok":true,"marker":{"name":"DUMMY_LOAD_CONFIRMED","written":"...Z"}}
-> dummy_load_clear: {"ok":true,"exit":0,"step":"dummy_load_clear"} (no marker: none is written)
-> ptt_line_clear: {"ok":true,"exit":0,"step":"ptt_line_clear"} (no marker: none is written)
-> bench, first_on_air, when the key ends: gale-key's key reply {"ok","exit","reason","keyed",
   "keyed_s","unkey",...}; for first_on_air also "marker"
{"cmd":"step_cancel"} -> {"ok":true,"released":true|false}
```

- **The steps that key nothing** (`dummy_load`, `dummy_load_clear`, `ptt_line`, `ptt_line_clear`) go
  to gale-key as its `prepare` of kind `step:dummy_load`, `step:dummy_load_clear`, `step:ptt_line`
  or `step:ptt_line_clear`, and its `step`, as they are. gale-key holds the token; the controller holds nothing for them.
- **The clear step**, `dummy_load_clear`, clears the dummy-load confirmation [2, "The dummy-load
  interlock"]. It keys nothing, names no service, is made under EMCON as `dummy_load` is, and has
  a one-shot token of its own. Its question is "Clear the dummy-load confirmation: nothing keys
  into the dummy load until it is confirmed again.", and its typed answer is `CLEAR`. Its act
  answers `{"ok":true,"exit":0,"step":"dummy_load_clear"}`, with no `marker`, because none is
  written; a refusal is `{"ok":false,"exit":N,"reason":"..."}`. The prepare is refused when there
  is no `DUMMY_LOAD_CONFIRMED` to clear: "the dummy load is not confirmed: there is nothing to
  clear". A voided one may be cleared. It is not a row of `steps`: the `dummy_load` row's
  `written` says there is one to clear. The core passes it on as it does `dummy_load` (core
  `docs/api.md`, "Steps", phoenix_nest_mars#7).
- **The clear step of the PTT line**, `ptt_line_clear`, takes back the PTT line step [2, "The steps
  on the screen"]. It keys nothing, names no service, is made under EMCON, has a token of its own,
  and is taken also when no step is recorded. Its typed answer is `CLEAR`.
- **The steps that key** (`bench`, `first_on_air`) run this sequence. Steps 1 to 3 and 6 are Data
  link; steps 4 and 5 hand down to gale-key (Physical):
  1. **Claim** the radio for the step: owner `step`, kind `operator`, at the service's
     `priority.operator`, `hold_s` `claim-max-s` (120 s). The claim is the controller's own, as a
     send's is: `tune` and `release` from a caller are refused on it. A claim not granted at once
     is withdrawn and the step refused, "the radio is not free (<why>)": a step never waits in
     line.
  2. **Tune** to the channel, as `tune` does (frequency, DIG, frequency, read back), then read back
     once more. The channel is the one the request names, else the service's send channel
     (`status.send_channel`). It must be a USB channel of the service in the channel table. A
     refusal releases the claim.
  3. **Hold** the claim. One step is held at a time: a second `step_prepare` while one is held is
     refused, "a step is under way". `steps.held` shows it.
  4. **Prepare** in gale-key: `prepare` with kind `bench` or `first`, the service, the channel,
     `tone` 1000 and `tone_s` 5, control `local`, `final` true and the claim. gale-key runs every
     gate and answers the token with the question and the answer it wants, which the controller
     passes up as they are. A refused prepare releases the claim.
  5. **The act.** `step` carries the token and the typed answer. The controller checks that it is
     the held step, that the claim is still granted and that the tuner has answered, then orders
     gale-key's `key` with the prepare's fields, the token and the answer as `confirm`, and marks
     the claim keyed. gale-key runs every gate again, asks `radio` just before PTT on, keys, and
     answers when the key ends.
  6. **Release** the claim when gale-key answers, whatever the result, and return to the schedule
     (send sequence, steps 9 and 10). A held step with no act ends with its claim: at `hold_s`, or
     on `step_cancel`.
- **Refusals**: "steps come from the core's unit only: <why>", "step is dummy_load,
  dummy_load_clear, bench, ptt_line, ptt_line_clear, first_on_air or ale_answer", "a step is under way", "no step is held", "the step held is <step>,
  not <step>", "the radio is not free (<why>)", "the tuner has not answered: nothing keys yet", and
  any refusal of the service's table, the channel table or the tune, as for `claim` and `tune`.
- **What it reports up.** `steps` is gale-key's `steps` reply [2, "The state reported up"] with
  `held` added: the dummy-load interlock's state and its age (`written`, `age_s`; `left_s` is
  null, because the confirmation holds until it is cleared or the antenna setup changes), the
  last bench key's result, whether the PTT line is confirmed, and whether the first on-air key is
  recorded, each with `attested` and `why`, and `next`. It never carries a call or a frequency.
- **A radio head** (the 857Draws unit, which keys itself: the station has no gale-key). The
  controller makes the dummy-load step itself, in gale-key's place, and it is the unit's transmit
  gate ("A radio head: the 857Draws unit", "The dummy-load interlock"). Nothing is asked of a
  gale-key socket the station does not have.
  - `step_prepare` of `dummy_load` answers gale-key's own step reply: a one-shot token, good for
    120 s, refused sooner than 0.5 s after the prepare, and bound to the step. Its question is
    gale-key's, "The radio's antenna output goes to a dummy load, now.", and its answer is
    `DUMMY LOAD`. The controller holds the token.
  - `step` of `dummy_load` with that token and answer writes the interlock on the Pi and answers
    `{"ok":true,"exit":0,"step":"dummy_load","marker":{"name":"DUMMY_LOAD_CONFIRMED","written":"...Z"}}`.
    A wrong answer, a spent or stale token, or a write that fails or does not read back as holding
    writes nothing and is refused with why.
  - `step_prepare` and `step` of `dummy_load_clear` (gale-key's question, typed `CLEAR`, a token
    bound to the step) remove the file on the Pi and read it back absent, answering
    `{"ok":true,"exit":0,"step":"dummy_load_clear"}`. A removal that fails or does not read back
    absent is refused with why. The prepare is refused when the last read found no file: "the
    dummy load is not confirmed: there is nothing to clear".
  - `bench`, `ptt_line`, `ptt_line_clear` and `first_on_air` do not apply on a radio head. Each row of `steps` carries
    `"applies": false` and `ok` false, with its why. `step_prepare` and `step` refuse them with that
    why:
    - bench: "not on the 857Draws unit: every key on it needs the dummy-load interlock, and a send
      from COMPOSE is its bench key";
    - ptt_line: "not on the 857Draws unit: its PTT is the Pi's DRAWS hardware line, keyed by
      draws-send, and no gale-key keys it";
    - first_on_air: "not on the 857Draws unit: it is tested on the dummy load only (Alex,
      2026-11-28), so every key on it needs the dummy-load interlock".
  - `steps` is answered by the controller, in gale-key's shape. `dummy_load` carries `ok`, `why`,
    `written`, `age_s`, `left_s` (always null) and `attested` from the interlock as last read from
    the Pi.
    `next` is `dummy_load` while the interlock does not hold, else null. `held` and `ptt` are null.
    While `draws-dry-run = yes`, `note` says "draws-dry-run = yes in gale-rx.conf: the unit keys
    nothing, whatever the interlock".
- **ALE ANSWER** (`ale_answer`; Alex, 2026-11-30: "it should grant ale like we grant dummy load",
  "we used the steps walk that the whole point of the fucking test harness"). The step that grants
  `ale` ("The called station's answer", above) for a service, as the DUMMY LOAD step confirms the dummy
  load. `step_prepare` takes `service` (required) and becomes gale-key's `prepare` of kind
  `standing:ale` for it: every gate of a standing grant (the table lists `ale`, EMCON,
  the PTT and on-air approvals). The reply carries gale-key's token, and the question "Answer ALE calls
  to this station's own address, under automatic control, until the run ends or it is turned off.",
  whose typed answer is `ALE ANSWER`. `step` with that token and answer becomes gale-key's `grant` of
  `ale` for the service, and answers `{"ok":true,"exit":0,"step":"ale_answer","mode":"ale","service":S}`.
  A wrong answer, or a token no ALE ANSWER prepare gave, is refused and grants nothing. `steps` carries
  an `ale_answer` row: `ok` when `ale` is granted for every service whose table lists it, `granted` and
  `services` by name, `why` when not, and `applies` false, with the reason, where the radio cannot key
  ALE: on the 857Draws unit without the held-open ssh connection, "draws-ssh-hold is not yes in
  gale-rx.conf: without the held-open connection the 857Draws unit cannot start an answer inside Twr"
  ("ALE on a radio head: the timing", below), or no ALE link control. On the 857Draws unit with it,
  the controller makes the step and holds the grant ("The called station's answer on a radio head"). `--fresh` walks it after DUMMY LOAD on the station
  where it applies, T2 reads the row, and the test menu turns `ale` off (`standing_off`) when its run
  ends, pass or fail. The core takes it as its sixth step.
- **No other caller.** gale-term, the installers and station tools have no step request of their
  own. No program asks for a step on a schedule, for an automatic mode or under a standing grant.

## ALE link control (Data link: the ALE sublayer)

ale-link (`src/ale_link.cpp`, `docs/ale-link.md`) is a link controller under this controller, as
141B Appendix D, figure D-1 draws it [4]. It makes, holds and ends 2G ALE links (141B Appendix A).
It never writes CAT, never asserts PTT and never talks to the core. Its frames reach the air only
as orders this controller gives gale-key, one order per frame, through every gate a burst passes.
A station that scans is reached by a scanning call ("A call heard on the scanner", below).

### Who runs it, and its audio

- **One ale-link per radio**, a child of the controller, in the controller's own unit. A radio gets
  one when it is a row the controller keys through gale-key (`driver` `gale-rx`, `ptt` `gale-key`,
  `transmit` true), `ale-link` names the program in `gale-rx.conf`, and the service of the radio's
  current channel lists `ale` in its table's `radio.waveforms`. Its settings in `gale-rx.conf`:
  `ale-link` (the program; empty, the default: no ALE link control), `ale-port` (4790) and
  `ale-audio-source` (empty: `audio-source`). Its `--self` is that service's
  address by the core's rule: the first address of the table's `identity_file` that matches
  `call_pattern`, else the station call (gale-key's `service_call`). When the radio moves to a
  channel of another service, the controller stops it and, if that service lists `ale`, starts it
  again with that service's address: one service is one network, and a link never crosses two.
- **Receive audio** is the radio's live receive feed: the RTP L16 stream of `audio-source`
  (`rtp:GROUP:PORT[:IFACE]`), read by `tools/live_110a.py cat` into ale-link's standard input. It is
  one more reader of the stream, beside the recorder and live-110a, never in their path
  (`docs/live-receive-plan.md`, fan-out F2). A radio with no RTP stream runs no ale-link, and
  `status` says why.
- **Transmit audio** goes to the controller, never to a sound card. With `--tx-dir DIR` (the
  controller's outbox or private ALE directory), ale-link renders each frame whole to a WAV there (48 kHz mono S16) and
  announces it on its control socket: `TX N STATE PEER FILE MS`. It counts the frame as on the air
  from that moment, and as over only when the controller answers `TXDONE N` (gale-key's key has
  ended). `TXFAIL N REASON` (not keyed) ends the handshake under way, reported `FAILED PEER not
  keyed: REASON`. When gale-key's reply carries `played_end` (its player's start plus the frame's
  length), the controller relays it as given, `TXDONE N end=<played_end>`, and ale-link takes that as
  the frame's end in place of the moment `TXDONE` arrives. So ale-link's reply windows are timed from
  the frame's audio, never after its end, and not from the key's tail (`docs/ale-link.md`, "The reply's
  start"). Only gale-key asserts PTT; the controller relays; ale-link reads.
- **The control socket** is ale-link's TCP socket on 127.0.0.1, and the controller is its one client.
  Departure: TCP has no `SO_PEERCRED`, so another local process could connect. The controller
  therefore keys a frame only when one of its own claims accounts for it (below). Any other frame is
  answered `TXFAIL` and logged `ALE-FRAME-REFUSED`.

### Asking for a link, and reporting it (link control [4, D.4.2.8.1])

An operator terminal without a messaging outbox sends a controller claim after its own
confirmation dialog, for example
`{"cmd":"claim","kind":"operator","service":"S","to":"TEST2","confirmed":true,"amd":"TEST 123"}`.
Omit `amd` for a plain call. The terminal attests to confirmation with the JSON boolean
`true`. The controller requires it for every operator call without an outbox and for every
AMD call. Existing plain calls with an outbox keep their confirmation flow.

With no outbox, 2G ale-link writes frames in `PRIVATE/ale-tx` (0700). The station still
needs its channel and identity settings and a live EMCON authority at gale-key's loopback
`core-api`. The terminal can answer both `status` and `emcon` there with `ok` true and
the current boolean `emcon`. Missing or uncertain status prevents keying. Automatic
origination requires an outbox. Answers still require the standing grant.

AMD is one to 90 Expanded-64 characters (ASCII space through underscore, MIL-STD-188-141B
A.5.7.2.3 and Table A-XV). Invalid input is refused before queuing. The individual 2G
call uses `LINK TO [SCAN MS] AMD TEXT`, with AMD between the calling cycle and TIS
(A.5.5.3, Figure A-29). It uses baseline ALE even on an AQC-enabled service. Polls,
follow-on requests and RLSU cannot carry inline AMD.

No new core request. A link is asked for with the existing `claim`, with `to`:

1. `claim` with `service`, `kind` `operator` or `automatic`, `to` (the ALE address), and optionally
   `channel`. It is queued and granted on a radio that transmits, as every claim is.
2. On the grant the controller tunes to the channel (the one named, else `send_channel` of the
   service), reads it back (send sequence steps 3 to 5), then sends ale-link `LINK TO`.
3. Every frame ale-link announces for that address (the call, the acknowledgment, the TWAS) is keyed
   under the claim: one gale-key `key` order each, with kind `air`, `wav`, `wav_sha256`, `service`,
   `channel`, `claim` and `final` false. `control` is `local` for an operator claim; an automatic
   claim names its service's first granted mode other than `ale` (below). Before each order the controller checks the channel against the
   service's table again (send sequence step 1).
4. `LINKED` puts the station in the claim's `linked` and in `status.linked`:
   `[{"radio","service","channel","to","addresses","role":"caller"|"called","claim","since","lqa":{"rx","tx"}}]`
   (labels and LQA only, never a dial). `addresses` lists every self address mapped to the linked node
   in the service's `peer_5066_addresses.txt`, in file order. For an unmapped peer the list contains
   only the raw peer address. `to` is always the first item.
   `FAILED` releases the claim, and its reason goes in the log
   and in `status.ale.last`. Each entry of `status.ale.last` (newest first, at most 20) is
   `{"claim","to","service","channel","role","result","why","at"}`: `role` `caller` for a claim with
   `to`, `called` for the answer claim; `result` `linked`, `failed` or `released`. A call to this
   station it did not answer (no `ale` grant, or any other refusal of the answer) is an entry too,
   `role` `called`, `result` `refused`, with the refusal's why, so the kiosk shows it. A call this
   station placed that linked carries, on its `linked` entry and every later one, `reply_ms` (where
   the called station's response started, in ms after the call left the air), `twr_ms` (Twr),
   `reply_early_ms` (the most `reply_ms` can read early; null when that is not bounded) and
   `reply_unmeasured` (the terms not in it), as ale-link reported them on `LINKED`
   (`docs/ale-link.md`, "The reply's start"). An entry has none of them when ale-link gave none.
   On a radio head, the answer claim's entries carry `unit_times`, the answer frame's phase times as
   a send's ("The called station's answer on a radio head", below).
5. **A message on the link.** A SIS message whose service is the service of a linked claim on the
   transmitting radio rides that claim. There is no new claim and no retune. The controller sends
   ale-link `HOLD` and waits for `HELD`, keys the burst under the link's claim (send sequence step 6),
   then sends `ACTIVITY TO` and `UNHOLD`. The SIS destination is still the all-stations address, and
   the U_PDU is not opened. The link holds the channel, and the burst goes on it. A message that comes while
   another rides the link waits its turn on the link (`send-waits-link`), in the order they came, and rides when
   the one before is over. It takes no claim of its own: a claim behind the link's is never granted while the link
   holds the radio (choice 6, 2026-12-01: such a message was refused at `send-wait-s`). Its time to live, else
   `send-wait-s`, bounds the wait; one that runs out is refused, with why. When the link ends before its turn, it
   goes on as any message no link carries (`send-link-ended`): under a claim of its own, through every gate, on the
   channel it was taken for, never keyed as though it had ridden. The same on gale-key's path and a radio head's.
   If the link ends during the key, the claim stays in `ending` until the send finishes. The controller
   sends `UNHOLD` without refreshing the ended link. A later receipt needs its own `HOLD` and `HELD` (#184).
   Every refused send logs its why (`send-done`).
6. `release` of the claim sends `RELEASE TO`, keys the TWAS under the claim, and on `UNLINKED`
   releases the claim and returns to the schedule. Nothing else ends a link from this end: its claim's `hold_s` does
   not ("How long a link lives", below).
7. A link that ends on Twa (MIL-STD-188-141B A.5.5.3.5.2): ale-link reports `UNLINKED TO no activity for Twa`, then
   keys its courtesy TWAS. Each side keeps its claim for that frame (ALE state `ending`) and releases it
   when the frame finishes, on refusal or after 10 s if no frame arrives (`TWAS_WAIT_S`).
8. No claim is released while a key under it is under way. `release` keeps the release (`release_after_key`, logged
   `claim-release-deferred`) and makes it on the first pass after the key ends, so the radio is never retuned to the
   schedule under a burst.
   On gale-key's path the tune is also deferred
   while gale-key reports keyed (`keyer_guard`); a radio head has no such guard, so this rule is its protection.
   Choice 6, 2026-12-01: Har's TWAS after Twa was keying through draws-send when the claim was released at `UNLINKED`;
   the 857Draws unit was tuned to its park under it, draws-send exited 1, and every send to the unit stopped until a
   restart.

**How long a link lives** (Alex, 2026-12-01: *"Remove the hard limit that cuts an ALE link at about 110 s. A link
should stay up as long as traffic is flowing, and end only on Twa idle or an end key, per 141B."*). A link ends only
as MIL-STD-188-141B Appendix A ends it: on Twa, 30 s with no activity (A.5.5.3.5.2); on the operator's end key, `r`
(`release`, the TWAS, A.5.5.3.5); or on the peer's TWAS. A claim that holds a link (ale state `linking`, `answering`,
`linked`, `releasing` or `ending`: the caller's claim with `to`, and the called station's answer claim) is never
released for its `hold_s`, however long the link has been up. Before it holds a link (tuning, ale-link starting) its
`hold_s` still bounds it. Every message on the link, sent or heard, tells ale-link of the traffic (`ACTIVITY`), so Twa
starts over: A.5.5.3.5.2 ends a link when "no voice, data, or control traffic is sent or received by a station within
... Twa". A message this station sent counts when its key ends (`ACTIVITY`, `UNHOLD`). A burst decoded on the link's
radio counts when it is decoded, whether or not the core takes it up (over indication capacity, no SIS socket, the core not
bound); a burst that was our own transmission (its air time overlaps our key's, `docs/live-110a.md`), or heard on another radio, does not. ale-link itself starts Twa over on
every ALE frame from the peer.

While a claim holds a link, the controller asks the link's modem `STATUS` every 5 s. With no link held it asks ale-link
every 5 s too, and again 1 s after a dial change or a transmission of our own, but not while the 3G modem (RLSU) is the
selected one. ale-link's answer has a channel word, which is `status.ale.channel`, a label only: `state` is `busy`,
`clear` or `unknown`, with `over_db`, `age_s` and `why` when there are any (`tools/ale_ctl.py` `channel_view`). RLSU's
modem gives no channel word.

The bound against a stuck link is ale-link's liveness, never the link's age. While a claim
holds a link, with no line from ale-link for 90 s (3 Twa), ale-link is stopped, logged
`ale-link-stop` ("ale-link sent no state report ..."), every claim held for a link is released with `failed`, and
ale-link is started again. A linked claim whose peer two `STATUS` replies running do not list is ended too, `failed`
("ale-link's STATUS lists no such link"): ale-link reports `UNLINKED` when a link ends, so this is an end that was
lost. An ale-link that exits, or closes its socket, ends every link at once, as before.

**The operator's ALE call from the kiosk.** The core sends this `claim` on the operator's y, and
only then (phoenix_nest_mars `docs/api.md`, "ALE calls"): gale-web's station book (BOOK, `l` on the
picked entry) asks one question naming the address, the service and the channel, and on the
keyboard y the core sends `{"cmd":"claim","owner":"core","service":S,"kind":"operator","to":ADDRESS,
"channel":LABEL}`. It is an operator claim, so every frame keys under control `local` through
gale-key's gates, never under `ale`. BOOK shows the call's state from `status` (calling, linked, or
failed and why), the links, and the calls this station answered or refused; `r` ends the link
(`release`, the TWAS). Station tools and the harness may still ask for a link the same way.

### Keying inside 141B timing (Physical, measured)

A response starts at the word phase, 2 Trw (784 ms) after the call ends (`docs/ale-link.md`, "Word
phase"). Annex B's slowest Twr is 10 Tw (1306.7 ms). Our ale-link accepts a reply's first word
until Twr + Tdrw + 150 ms (2241 ms). Per-order keying adds gale-key's lead (from the order to the
audio's start) to the 784 ms.

Measured on 2026-11-30 on Saga (6 cores, load 1.8) with `tests/ale_key_timing.py`, two runs of 10 orders each.
The real `gale_key.py --serve` ran against `tests/test_gale_key.py`'s fakes, with a 1.568 s
four-word frame. The real FT-897D driver ran against `tests/test_gale_rx.py`'s fake radio on a pty:

| What | Min | Median | Max |
|---|---|---|---|
| gale-key lead: the order sent to the player started (the gates, the `radio` ask answered at once, the WAV read and hashed, the 48 kHz copy written, the watchdog, PTT on, 50 ms settle) | 147 ms | 154 and 170 ms | 227 ms |
| The controller's `radio` answer: the FT-897D CAT read of frequency and mode (asked twice per order) | 50.5 ms | 50.7 and 51.1 ms | 51.4 ms |
| gale-key tail: the player's end to the reply (PTT off, unkey, the log) | 18 ms | 25 and 22 ms | 64 ms |

So the lead on a station is about 255 to 275 ms median and 330 ms at most. The response starts about
1040 to 1115 ms after the call ends, inside 10 Tw with at least 190 ms to spare. **Per-order keying
meets the window, and no gate is moved for timing.** It is not inside Annex B's 5 Tw (653 ms) "fast
equipment" figure, which ale-link already misses by its 784 ms word phase. Not measured: the real
aplay's and the sound card's start, the SCU-17, and a loaded host. The tail makes `TXDONE` up to
64 ms later than the audio's end, so ale-link's reply window opens that much late, which is lenient.

### ALE on a radio head: the timing

On the 857Draws unit, ALE ANSWER applies only with the held-open ssh connection configured
(`draws-ssh-hold = yes`). Without it, `steps` says "not applicable: draws-ssh-hold is not yes in
gale-rx.conf: without the held-open connection the 857Draws unit cannot start an answer inside Twr",
`status.ale` says the same, and no ale-link runs. With it, ale-link runs, and the answer keys as "The
called station's answer on a radio head", below, describes.

- **The window.** The answer must start within Twr of the call's end. Annex B's slowest Twr is 10 Tw
  (1306.7 ms) (`docs/ale-link.md`, the timing table).
- **Where the budget starts.** ale-link announces the frame at the word phase, 802 ms after it
  decodes the call's end (`docs/ale-link.md`, "The handshake, virtual time"). On Har it decodes
  that end late by the RTP receive chain. That chain is recorded as about 105 ms to the loopback
  (`docs/live-receive-plan.md`, 4.3). ale-link reads the stream directly, and its own share is not
  measured.
- **The budget.** That leaves 400 to 505 ms from the frame's announcement to the audio's start. On
  Gangleri, gale-key takes 255 to 330 ms ("Keying inside 141B timing", above), which fits.
- **What the unit does first.** Every step below runs in series, before the audio starts:
  - the controller reads the operator's DUMMY LOAD attestation back from the Pi's marker
    (`unit_order`, below); since 2026-12-01 an answer frame does not ("The called station's answer on a
    radio head", below);
  - draws-send copies the file and checks its sha256 on the Pi;
  - draws-send renames the file and runs draws-txwav (phoenix_nest_mars
    `stations/draws-pi/bin/draws-send`);
  - draws-txwav runs `soxi`, `flock`, `mktemp` and a `sox` resample, starts its watchdog, and then
    raises PTT;
  - after PTT on, the audio starts. The old sweep put it 179 ms after PTT on, with the `PTT_LEAD_MS` of
    150 ms ("857Draws passband", `docs/har-dev-host.md`, step 3 of the method): the lead plus draws-ptt's
    own run of the DUMMY LOAD attestation check and aplay's start. Since 2026-12-01 it is measured on every
    send ("The Pi's play start", below).
- **The PTT lead to 100 ms** (Alex, 2026-12-01). Ruling on Har's answer timing, in his words:
  *"no to "Hand over at end detection". It puts the tones about 117 ms off the received word phase, which breaks 141B Trwp, and stage 4 includes JITC conformance. No to "Faster end detection" too, since it changes 141B end detection. Keep the read-back drop, and also shorten the Pi's 150 ms PTT lead (the part of Har's 167 ms PTT-on step) to about 100 ms on feat/draws-station. Together they should clear the roughly 8 ms Twr miss and stay on the word phase. Choice 6 will show whether the first tone gets clipped on the dummy load."* phoenix_nest_mars `feat/draws-ptt-lead` sets `PTT_LEAD_MS=100` in
  `stations/draws-pi/config/station.env`. That file is a template. The Pi reads its own
  `/etc/draws-station/station.env`, and `--fresh har` sets `PTT_LEAD_MS=100` there through `har.map`'s
  key line, the one key it may edit in that file (`docs/deploy-station.md`, "The DRAWS Pi").
- **Measured with one ssh session per order** (choice 6, 2026-12-01, T3's "Har's order to air", two
  sends). The read-back of the DUMMY LOAD attestation ended 306 and 309 ms after the order. draws-send started 11 to 13 ms
  later. PTT on came 970 and 994 ms after the order, so the audio started about 1150 to 1175 ms
  after it. The Pi's PTT off came 21 and 22 ms before draws-send's end on Har, so the two clocks
  agree to within about 20 ms. One ssh session costs about 300 ms, and the three take most of the
  time, so the file path took about 2.3 to 2.9 times the budget.
- **`--no-phase` does not close the gap.** Answering at the end of the call's detection (Tlww
  392 ms + 150 ms) instead of at the word phase gains about 240 ms. It also puts the answer off the
  word phase (Annex B, Trwp).
- **The departure not taken.** Twr + Tdrw (2091 ms) is when a caller must have found the answer, not
  when it must have started. Building to that wider window would depart from 141B.

**The Pi's side of the answer** (Alex, 2026-12-01, since Twr was still missed by 6.1 ms on choice 6). Three
changes on the Pi, from phoenix_nest_mars `stations/draws-pi` (README, "The held transmit device"):

- *The held transmit device.* `draws-txplay` keeps the Pi's sound device open between transmissions,
  playing silence. draws-txwav hands it the converted file before PTT on, and it starts the file
  `PTT_LEAD_MS` after PTT on, counted on the device's own queue. There is no aplay to start and no device
  to open after PTT on. The file still moves whole. When the player is down, busy or refuses the file,
  draws-txwav plays with aplay as before, and logs that it did. The flock, the watchdog,
  the authorised channel list and PTT low on every exit bound every key as before. The player never keys.
- *No second DUMMY LOAD check for an answer frame.* gale-rx sends an answer frame with
  `draws-send --ale-answer` (`unit_ale_order`). draws-txwav checks the operator's DUMMY LOAD attestation
  itself, as on every send, and its `draws-ptt on --checked` skips draws-ptt's own second run of the
  check. `--checked` is taken only while draws-txwav holds the tx lock. Ordinary sends keep both runs. It
  is the operator's DUMMY LOAD attestation: there is no sensor.
- *The Pi's play start.* draws-txwav's tx line carries `play_start` and `player`. With the held player,
  `play_start` is when the file's first frame reached the DAC, by the device's own delay. With aplay, it
  is when aplay was started, before its device open and buffer fill. gale-rx puts both on `unit_times`.
  T3's "Har's order to air" lines show PTT on to audio from it, and Har's BOOK answer line shows it as
  `answer_play_ms` ("the player started"), with the sum running to the audio's start
  (`docs/ale-link.md`, "The answer's timing").

**Held-open ssh** (Alex, 2026-12-01: "Held-open ssh"). Har keeps one ssh connection open to the
Pi, and all three orders ride it, as does the tune ("A radio head: the 857Draws unit", below, "Held-
open ssh"). The file still moves whole and plays on the Pi, the DUMMY LOAD attestation is still read back on every
send, and nothing on the Pi changes. A session over an open master skips the key exchange and the
login: against saga's own sshd, reuse took 33 to 60 ms, where a new session took 0.27 to 0.61 s.
On Har that is not measured yet. T3's "Har's order to air" measures it on every run, and each send's
lines say whether it was held.

### Tuning

The controller tunes by CAT and reads back before the first frame (step 2). ale-link is told
`LINK` only after that. While a claim holds the radio, no schedule tune moves it (the claim rule,
"The send sequence"). `tune` from a caller is refused on an ALE claim, as on a send's, and
`channels_reload` is refused while it is held. The called station answers on the channel its radio
is on, where it heard the call, and tunes nothing.

### A call heard on the scanner (Data link; Alex, 2026-12-01)

Alex, 2026-12-01: *"why would we try and make har scan knowing that its not going to work well when we allready
have scanning down pat on the rsp2, knowing both units will have a sdrplay unit. make the test go the other way
today"*. So the station that is called scans on its wideband receiver (the RSP2 on Gangleri), and the station
that calls (Har) opens its call with a scanning call. This brings stage 5's "a call to this station heard on the
RSP2 moves the FT-897D to that channel" forward into stage 4.

- **The caller's scanning call** [MIL-STD-188-141B A.5.2.5.1, A.5.5.3.1, Figure A-29]. A call in a service whose
  scan plan carries a `scan_rate` line (its network scans) opens with Tsc: the called address's first word, under
  TO, repeated for 2 Trw per channel of that scan plan. Tsc is never under one scan period, Ts = C / rate, and at
  most Ts max, 50 s [Table A-XV] (`tools/scan_set.py` `scan_call_ms`). The controller sends ale-link
  `LINK ADDR SCAN MS`, and `status.ale.last` shows `scan_call_ms` on the caller's outcomes. The caller then waits
  Twrt = Twr + Tt for the response [A.5.5.3.1; Annex B, Tt 8 Tw first try] (`docs/ale-link.md`). The amateur
  HFN plan has 9 channels: Tsc is 7056 ms.
- **The scan rate** [A.4.2.1: 2 and 5 channels per second]. The amateur scan plans carry `scan_rate 2`, and the
  window dwell is made from it so one cycle over the windows is Ts = C / 2 s (`tools/qrg_plan.py --scan-rate`,
  `tools/merge_plan.py`): 9 channels in 4 windows, dwell 1.125 s, Ts 4.5 s (the automatic-control channels
  alone: 8, 1.0 s, 4.0 s). Every channel of a window is decoded for the window's whole dwell, so each is watched at
  least Td(2) = 500 ms.
- **The cue** [A.5.5.3.2: on "TO JOE" the controller "shall stop scan"]. ale-scan checks each word it decodes: a TO
  word carrying the first word of one of its own addresses (`--own`) is a cue, kept with its channel and time
  (`src/scan_cue.h`). The scanner's driver asks for them with `cues SEQ` every 0.25 s. A cue whose word is under
  5 s old, on a channel of the service in the channel table of record, moves the transceiver there when all of
  these hold: it is a radio this controller keys through gale-key; no claim holds it; no ALE frame or link of this
  station is under way; the service's `ale` answer is granted; and the service's table allows that answer there
  (send sequence step 1, automatic control). The channel becomes the radio's target, as a schedule slot would,
  with no claim, so the answer claim can take the radio. The scanner is held on the channel (`scan_hold`).
  Otherwise the cue is noted, not followed, with why.
- **The answer** is the called station's answer as above, keyed through gale-key under the `ale` grant, on the
  channel the cue moved the radio to. ale-link reads the whole call there, so a call to another address whose
  first word is the same draws no `CALLED` and no answer.
- **The end.** The cue ends when the link it led to ends (the answer claim released), or after Twce = 2 x own Ts
  [Table A-XV] with no answer claim, Ts being the scanner's `cycle_s` (5 s until it has said one). Each later
  word of the same call on the same channel moves Twce on. Then the scanner is released (`scan_release`) and
  the schedule takes the radio back. The scanner's hold on the channel is `claim-max-s` plus Twce; while the answer
  claim holds the link it is asked again at half of that, so it never lapses under a link that outlives it, and it
  lapses by itself if the controller stops asking.
- **Status.** `status.scan_cue` is `{"active": {"channel","service","since","answered"} | null, "last": [...]}`,
  the last 10 cues each with `result` (`followed`, `not followed`, `ended`) and `why`. Labels only, never a dial.
  A followed cue, active or in `last`, carries its times, UTC to the millisecond: `heard_at` (the first word's
  sample time, the scanner's), `followed_at` (the retune ordered) and `tuned_at` (the radio read back on the
  cue's channel). The ALE leg reads them for its MEASURED lines (`docs/test-procedure.md`, 4a).
- **The caller's channel.** The caller picks it in BOOK (Alex, 2026-12-01: "BOOK picks the channel"; the calling
  station chooses the channel it calls on, 141B A.5.5.2.3): `l` opens the pick, the radio's channel as now at the
  top. The core's `ale_call_prepare` carries the pick, and the claim names it, so the controller checks it as it
  checks every claim's channel (`channel_of`, then the table's step 1) and tunes it before the call (`claim_tune`),
  as for any claim with a channel.
- **The kiosk** shows the call heard as it always has, from the scanner's words: the frame's state word reads
  `Incoming` for 60 s (gale-web `frame/radio-state.ts`), and MAIN's Incoming panel names the call.

### The called station's answer: the standing grant of `ale` (Alex, 2026-11-30)

The called station's response has no operator act behind it, so it is a key under automatic
control (141B Appendix A: the called station answers on its own; 47 CFR 97.221). Alex chose a
standing mode for it, `ale` (`tools/services.py` `AUTOMATIC_MODES`), which the operator grants with
a y, as the other modes, and which a service's table lists in `automatic_modes` (amateur does).
Every gate stays per key: the automatic-control segments, EMCON and the `radio` read back.

- **The answer claim.** On a `responding` frame with no claim of its own for the caller, the
  controller takes a claim for the answer: owner `ale`, kind `automatic`, on the channel the radio
  is on, at the service's `priority.automatic`, granted now or not at all (the reply window cannot
  wait in line). It holds the radio while the link holds (no retune), and ends with the link.
- **What `ale` covers** (#184). The station can answer an individual call to its own service address.
  The controller accepts `responding` within 5 s of a matching `CALLED` from ale-link. It accepts
  `terminating` only for the same peer and claim on an established called link, including the bounded
  Twa wait above. MIL-STD-188-141B §§A.5.8.1.5.9.1–2 define departure from the linked state and
  directed termination (Table A-XLIV, transaction 4). Calls and acknowledgments remain excluded. The order carries
  `ale_answer {to, peer}`, and gale-key refuses an `ale` key whose `to` is not the service's own
  address (its identity file, as the ID call is read), or whose `to` or `peer` is a wildcard, net,
  group or AllCall address. It also refuses `ale_answer` under any other grant. A message never keys
  under `ale`: an automatic SIS send names the first granted mode other than `ale`. An automatic link
  claim keys its frames under such a mode too, and is refused when there is none.
- **A grant lives in gale-key's memory only** (`tools/gale_key.py`, `Service.grants`). A restart of
  gale-key ends it, as EMCON, a silent core, or an unreadable keying file do. The
  operator grants it again after a deploy.
  gale-rx reads gale-key's grants every 2 s (`GRANTS_POLL_S`), so the steps' ALE ANSWER row and the status
  stop reporting a grant gale-key has ended (a core restart ends it: "the core does not answer").
- **The kiosk** turns it on (`standing_prepare` with mode `ale`, then `key_confirm`) and off
  (`standing_off`, which the core passes down as `revoke`), on SETTINGS (`a`). The test harness grants
  it through the ALE ANSWER step ("Local requests: the steps"), as it confirms DUMMY LOAD.

### The called station's answer on a radio head (Alex, 2026-12-01)

Har has no gale-key, so the controller holds the `ale` grant itself. Alex ruled on its gates, in his
words: *"Option 1, named honestly. There is no dummy load sensor. The DUMMY LOAD step is my
attestation, and the station just reads it back. Har's ALE answers are gated by that attestation plus
the `ale` grant from STEPS, with EMCON and own-address-only kept. Don't call it an
interlock in code, docs or screens."* The operator's DUMMY LOAD attestation, read back from the
marker the DUMMY LOAD step wrote on the Pi, stands in for gale-key's PTT-confirmed and on-air markers,
which do not apply on a radio head.

- **The step.** ALE ANSWER in STEPS, made by the controller as it makes DUMMY LOAD on Har:
  `step_prepare` checks every gate below and gives a one-shot token, bound to the step and the
  service, with the question and the typed answer `ALE ANSWER`. `step` spends the token and checks its
  age: over 120 s old, or answered within 0.5 s (gale-key's time-to-live and too-soon rules), it is
  refused. It then checks every gate again and grants `ale` for the service.
- **In memory only.** The grant is not written anywhere, and a restart of gale-rx ends it.
- **No read-back on the answer frame** (Alex, 2026-12-01). Ruling on Har's answer timing, in his words:
  *"Drop the DUMMY LOAD Attestetion READBACK and see if that works. Its a gimic anyway"*. The answer frame no longer reads the DUMMY LOAD attestation back from the Pi
  before its order, which took about 64 ms of the reply window. The ALE ANSWER grant still reads it back,
  so STEPS still requires DUMMY LOAD. Ordinary unit sends (T3, the operator's sends) still read it back
  before each order.
- **The gates**, at the grant and again on every answer frame, but the last, at the grant only:
  - the held-open ssh connection is configured (`draws-ssh-hold = yes`);
  - the service's table transmits and lists `ale` in `automatic_modes`;
  - EMCON is off (the core's `status`; a core that does not answer counts as on);
  - no send is halted after a "may have gone out";
  - at the grant only: the operator's DUMMY LOAD attestation, read back from the Pi's marker.
- **Revoked** by `revoke` (the core's `standing_off`), as gale-key's revoke (a mode or all, a
  service or every one); when EMCON is on or the core does not answer, asked every 5 s while the grant
  is held; and when the DUMMY LOAD attestation, as last read back, no longer holds. A frame refused for
  EMCON revokes it too. ALE ANSWER makes the `ale` grant.

Radio heads also support service-specific `machine` and `auto_qsl` grants through the
kiosk's existing standing-grant confirmation. Each confirmation is single use and bound
to the service and mode. Non-ARQ automatic traffic passes the service and automatic
channel checks at submission and tuning. Before ordering the burst, the controller
checks EMCON, the current DUMMY LOAD attestation, the burst digest,
and the exact grant again. Attestation loss or EMCON revokes the radio head's grants.
- **The scope is unchanged.** Only the answer to an individual call whose TO address is this
  station's own keys under `ale` ("The called station's answer", above). The order must carry
  `ale_answer` with `to` the station's own address and `peer` an individual address. Group calls,
  AllCall and AnyCall stay refused, and no other frame keys under `ale` on a radio head: a link's
  closing TWAS is not keyed under it. Since 2026-12-01 an operator's own call keys its frames there
  under the operator's y ("A radio head: the 857Draws unit", "An operator's ALE call from the unit").
- **The key.** The frame is in the controller's unit spool (ale-link's `--tx-dir`), checked against
  the sha256 taken when ale-link announced it, and sent with draws-send over the held-open connection,
  from a thread, as a send is. Its result goes back to ale-link as `TXDONE` or `TXFAIL`. Its phase
  times, as a send's `unit_times` (the order, draws-send's start and end, and the Pi's PTT on and off;
  `gate_end` is null, since the frame reads nothing back), go on the answer claim's
  `status.ale.last` entries, so T3's "Har's order to air" can show them. A "may have
  gone out" stops every send to the unit until gale-rx is restarted, as a send's does.
- **Receive.** ale-link reads the unit's RTP stream. Where neither `ale-audio-source` nor
  `audio-source` names one, the controller takes it from the unit's settings on this host,
  `draws-rtp-env` (default `/etc/draws-station/rtp.env`, draws-rtp recv's own file): `RTP_DEST`, which
  must be a multicast group, `RTP_PORT` and `RTP_IFACE`. No map and no bare file names the group. Both
  readers set `SO_REUSEADDR`, so ale-link and draws-rtp recv each get every datagram.

## The 5066 node (Data link: STANAG 5066 ARQ on the ALE link)

Alex, 2026-12-01: STANAG 5066 ARQ goes over the client interface (SIS-01), with the 5066 node behind this
controller, so the core's message engine does not change. `tools/arq_ctl.py` runs it.

**Remote SIS clients (#181).** By default the node listens only on TCP 127.0.0.1:4791.
To serve trusted hosts, set `s5066-clients = 192.0.2.10 192.0.2.11` in `gale-rx.conf` with
their exact IPv4 source addresses separated by spaces, then restart gale-rx. The node listens on
all IPv4 interfaces at `s5066-port` and closes connections from any other address except 127.0.0.1
before reading a bind. Remove the setting and restart to restore loopback. This checks source
addresses only. Use a trusted network.

Connect to the station's address and bind an unused SAP (the controller uses 13 and 14 by default).
Send to the peer's 5066 address on the station's outgoing ALE link. The same link, PTT, band and
EMCON checks apply. The controller's record port and the core's per-service Unix sockets stay private.
Leave the appliance-core launcher settings alone.

**EMCON (#160, #168).** EMCON ends this station's 5066 link with nothing on the air, on a station with `gale-key` and
on a radio head. A radio head's grants and gates are in "The called station's answer on a radio head". A frame that
is on its way on a radio head is stopped and cut ("EMCON on a radio head").

- The controller asks the core for EMCON before it orders each transmission. Under EMCON it orders none. `gale-key`
  refuses one too.
- While a 5066 link or request is held, it also asks every second, and at once when the core revokes every grant.
- Under a link this station started: the node's requests are rejected with EMCON as the reason, the node is stopped
  and starts again with nothing queued, and the ALE link is released. Its TWAS is not keyed, also when EMCON is off
  again by then.
- An ALE link or call this station started is released in the same way when it has no 5066 link on it. A call that
  waits for the radio, the tuner or `ale-link` ends at once, and `status.ale.last` says that EMCON is on.
- A message that waits in the controller is not ended. It stays `written` in the core, so the core's release question
  counts it. It goes out only if the operator confirms the release.
- A link the far station started stays, so what that station sends is still received. A request of this station's on
  it is rejected as above, and the node is stopped.
- A core that does not answer ends no link. Nothing is ordered meanwhile.

**The node.** gale-rx runs one `s5066-node` (docs/s5066-node.md) as its child, in the service ale-link runs in,
once `gale-rx.conf` names it (`s5066-node`). It is the node's client on SIS, one TCP connection per SAP (13 and 14,
the core's), on 127.0.0.1 (`s5066-port`). It is also the node's channel: the node connects to gale-rx's record socket
(`s5066-channel-port`) and hands each transmission there. The node's address comes from
`local/<service>/own_5066_address.txt` and its peers from `local/<service>/peer_5066_addresses.txt`, both of which
`--fresh` deploys (docs/deploy-station.md, "The 5066 node address"). No address goes in the log or in `status`. The
node's timers follow Annex C, and `gale-rx.conf` may set any of them as `s5066-<key>`.

| key | value | why |
|---|---|---|
| `data_rate` | 600 bit/s | the 110A burst's rate; the node's own timers scale from it |
| `max_segment` | 200 bytes | a data frame of a few seconds at 600 bit/s |
| `max_tx_ms` | 127500 | Node default from STANAG 5066 Annex H §H.3, the largest EOT interval |
| `ack_wait_ms` | 9000 | the far station's turnaround, its ACK and ours, at 600 bit/s |
| `rx_guard_ms` | 1500 | the radio's switch back to receive and the modem's sync |
| `link_idle_ms` | 0 (never) | the node breaks no link for idleness: the ALE link's end breaks it ("The physical link's life", below) |
| `link_timeout_ms` | 120000 | the physical link given up after two minutes of no progress |
| `confirm_wait_ms` | 60000 | the far client's DATA DELIVERY CONFIRM |
| `link_tries` | 10 | PHYSICAL LINK REQUEST tries (Annex B) |
| `ack_repeats` | 2 | each ACK-ONLY sent twice on a lossy channel |

**Data ACK timing.** Edition 4 §C.7.5.6 permits retransmission without an ACK and leaves the
interval open (MX C-0911, C-1120). The quiet wait covers burst end detection, peer decode and
handoff, one receive guard, reply preparation and carrier detection. Carrier pauses the timer.
At 75S and 75L the modem falls back to decoding the whole burst at finish
(`third_party/m110-modem/api/modem_rx.cpp`, `stream` fallback). The guard starts after that handoff.
For these modes the node uses at least 100% for `ack_wait_tx_pct` on data, the whole-burst
allowance in [Timers on this path](s5066-node.md#timers-on-this-path). The measured hand-over
to completion includes the selected preamble and all interleaver blocks. Streaming rates keep
the configured percentage (default zero). The controller reports the extra milliseconds from
its own hand-over to completion, a lower bound that excludes node jitter.

**ALE during the ACK wait.** MIL-STD-188-141B §A.5.5.3.4 and Table A-XV give 30 s as
the typical programmable Twa. §A.5.5.3.5.2 requires voice, data or control traffic sent
or received. Waiting in silence does not restart it. At the end of a 75S/L DATA-ONLY
or DATA-ACK key and on receipt of such data from the linked peer, the controller
selects the station's existing `link_timeout_ms` as the Twa preset for that interval
if longer. This is a station choice using the DTS no-answer bound (Ed4 §C.7.5.2.1,
MX C-1250). Ordinary traffic restores normal Twa. The answer grant is unchanged.

At 75L each full segment can occupy a separate key. The receiver acknowledges each
one after the guard (Ed4 §C.4.4.3, Table C-18, MX C-0174, C-0658). If the test drops
the sole D_PDU in the next burst, the radio still received data but the DTS owes
no new ACK. The sender waits the full §C.7.5.6 interval above before retrying.

**A message with ARQ.** The core asks for ARQ (transmission mode 1, client delivery confirm) while `status.linked`
shows `arq` true for the message's service and station. That holds only while the node runs, its SIS is bound, and an
ALE link is up to that station: one this station called, or one it answered while the caller's 5066 link is up (the
gate, below). Automatic data needs a standing grant in the service, as without ARQ. gale-rx hands the request to the node on the SAP the core used,
addressed to the linked station's node. The node's confirm comes when the far client has the message (Annex A,
A.2.1.7). gale-rx answers the core with it, and `status.last` says `delivered`. The node's reject is the core's reject.
With no such link, a request with ARQ is rejected (reason 3, the far node does not respond), and the core sends without
ARQ, as before.

Once the node reports CAS-1 made on the current ALE claim, gale-rx also routes an operator message
or receipt submitted as non-ARQ through that node, on either radio. A node refusal ends the send.
A plain burst queued before setup is refused if the link is made before its order. Voice and
channel-constrained submissions cannot be converted to ARQ. The journal records the SIS choice
(`sis-route`), outgoing D_PDU types (`arq-frame-route`) and receive filter result (`arq-frame-received`).

The node returns DATA DELIVERY CONFIRM by ARQ. Its sender therefore expects an Annex C ACK
(§C.7.5.6). ACK-ONLY copies need no further ACK. With no outstanding data, neither side has
a retry due and ALE can expire on inactivity (MIL-STD-188-141B §A.5.5.3.5.2).

A station can have several self addresses (MIL-STD-188-141B §A.4.3.2). For a mapped peer,
`status.arq.link.to` and `status.arq.ale_ends[].to` use the same station label as `status.linked[].to`.
The controller keeps the wire peer and claim for cancelling frames. A receipt can name another
self address of the same node on the established two-way link (STANAG 5066 Annex B §B-0005).

**The gate, on every transmission.** The node keys nothing itself. Each transmission it hands gale-rx passes the
gate first. Alex, 2026-12-01: the keying grant is scoped to the ALE link.

- No ALE link up in the node's service: refused.
- Each D_PDU must go from this node to the linked station's node, or the transmission is refused.
- At the station that called (the operator's claim), the frames go under that claim's control, local, as ale-link's
  own frames do.
- At the station that answered (the ALE answer's claim), only answers to what the linked station sent go, under the
  link's `ale` grant: PHYSICAL LINK ACCEPTED, REJECTED and BREAK CONFIRM, FULL RESET ACK, ACK-ONLY, WARNING, and the
  DATA DELIVERY CONFIRM or FAIL. They go only while a frame from that station came within 30 s (Twa). Its operator's
  own data (SAP 13: a receipt, K y) goes under local control, as the operator's y. It starts nothing else: a
  PHYSICAL LINK REQUEST, a BREAK, a FULL RESET CMD, or data of another SAP is refused.
- The station that answered offers ARQ (`status.linked[].arq`) only while the 5066 link the caller's node made is
  up here: from its FULL RESET ACK until a BREAK, a BREAK CONFIRM or a WARNING. A physical link once made is two-way
  (Annex B, B-0005), and the node sends on a made link without calling (`src/s5066_cas.h`, `submit`), so the
  receipt rides the caller's link and opens none. The node breaks no link for idleness, so the 5066 link holds as
  long as the ALE link does, and a receipt given at any time on the link rides ARQ.
- A D_PDU of a physical link made under an earlier ALE link or claim is refused, whatever it is ("The physical
  link's life", below).
- A refused transmission never reaches the air. The node is told it went, as if it were lost on the air, so its own
  ARQ recovers or gives up.

**The physical link's life** (issue #90). The ALE link owns the 5066 physical link: the node's link never outlives
it, and none made under one ALE link carries a frame on the next. gale-rx runs its node with `link_records = 1`
(docs/s5066-node.md, "The simulated channel"), which adds three records to the channel:

- `S`, from the node: its physical link to a peer changed state (idle, calling, made, breaking). gale-rx tags the
  link with the ALE link's claim when it leaves idle, and shows it in `status.arq.physical`.
- `L`, to the node: the link below is gone. The node declares its physical link to that peer broken at once, with
  nothing on the air, and rejects what was in flight (reason 3, the core sends without ARQ as before).
- `B`, to the node: break the made physical link, PHYSICAL LINK BREAK reason 1 (Higher-Layer-Request).

How each end goes:

- *Any ALE end, at either station*: the end key, Twa, a far TWAS, or any other unlink. The moment its ALE link is
  no longer the one a physical link was made under, gale-rx sends `L`. Both stations do this from their own ALE end,
  so a far end that never hears a BREAK is still idle within a second of its own end. `status.arq.link_ends` gives
  each, with why and the seconds to the node's idle.
- *The end key (BOOK r) at the station that called*: before its TWAS, gale-rx sends `B`. The TWAS waits for the
  BREAK CONFIRM, or one link wait after the BREAK's key end (`s5066-link-wait-ms`, else the ACK wait, less 1 s, so
  the node's own repeat of the BREAK is never asked for), whichever comes first; with no key at all, 10 s more. A
  new message by ARQ is refused while it waits, and the link reads not linked for ARQ. Then the TWAS goes, and `L`
  follows as for any end. `status.arq.breaks` gives each, `confirmed` or why not.
- *Twa*: no BREAK goes on the air. Both stations break locally with `L`.
- *A new link*: the gate refuses any D_PDU of a physical link made under an earlier ALE link or claim, so a BREAK or
  a resend from the last link never rides the next. The node makes a new physical link (PHYSICAL LINK REQUEST) on
  it.

`link_idle_ms` is 0, so the node's own idle BREAK is superseded rather than sized under Twa: it can never key
after the ALE link ends, and there is no BREAK-plus-CONFIRM to fit before Twa. Choice 6 on 2026-12-02 showed why the
old 28 s did not hold: Twa ended the link first, and the node repeated PHYSICAL LINK BREAK for 27 s on a link that
was gone, refused each time.

**A frame held at the link's end** (issue #95). On Har on 2026-12-02 an ARQ frame passed the gate, went to
draws-send, and keyed 1.4 s after Twa had ended the ALE link: nothing checked the link again once the PTT owner held
the order. Alex, 2026-12-02: *"An ARQ frame keying after its ALE link ended is a transmission with no link, so it
matters most on air. At link end, cancel any ARQ frame the transmit unit holds and refuse new ones."*

The controller checks the current peer and claim on unlink and on each loop pass (`end_watch`).
It records the end before status shows the link gone. When the link is no longer the one seen
last, its end is stamped (`status.arq.ale_ends`), and every frame passed for it and not yet keyed is cancelled:

- *Queued, or being built*: cancelled at once. A build that comes back later is thrown away, never ordered.
- *Ordered, held by the PTT owner*: withdrawn from it, and its answer ends the frame.
  - Gangleri: gale-key asks the controller (`radio`) just before PTT on and keys only under the order's claim. While
    the frame it holds is withdrawn, the report names no claim, so gale-key refuses it. While the frame is held the
    claim is keyed, so no other ARQ frame is ordered under it, and an ALE frame waits for the owner's answer ("ALE
    frames before a held ARQ frame", below).
  - Har: each ARQ order has a go file beside its WAV in the unit spool, and draws-send gets it as `DRAWS_SEND_GO`.
    draws-txwav's last act before PTT on, after the checks, the conversion, the lock and the held player taking the
    file, is to ask `go?` over the ssh it already runs on. draws-send answers `go` only while the file is there. The
    link's end removes it, so the answer is `stop` and draws-txwav exits 4 with PTT never raised. The key's end
    removes it too. `GO_WAIT_S`, 2 s in draws-txwav, bounds a lost answer only. A go read at once adds nothing between
    PTT on and the audio. The dry run's stamps show it: `go_at` a millisecond before `ptt_on`, and the audio 129 to
    133 ms after PTT on against 130 to 132 ms without the go (lead 100 ms; phoenix_nest_mars
    `stations/draws-pi/tests/dry-run.sh`, 4c').
- *Already keying*: let finish, and reported. The single-PTT-owner rule puts the end of a key with its owner, and the
  controller never drops PTT. gale-key's unkey would cut a burst, but draws-send has no cut short of a kill, which
  is exit 11, "may have gone out", and stops every send to the unit. A cut 110A burst carries nothing either: it
  has no EOM, and the far modem waits out its sync. 141B ends a link with a TWAS, never with a cut transmission. The
  far station's receive filter drops a frame heard after its own end, so the frame draws no answer. Because the gate
  restarts Twa, only a key that outlasts Twa from its gate pass can be on the air at a Twa end. The frame is `sent`,
  with its start (`key_at`) before the end (`link_end_at`).

A frame not keyed is told D, as lost on the air, so the node's ARQ recovers or gives up. It is counted
`cancelled` in `status.arq.tx`, with `cancelled_at`, never in `refused`. A new frame after the end is refused by the
gate, as before: no link. Every key carries its start: `key_at` is the Pi's PTT on, gale-key's audio start, or the
channel's send on the T1 stand.

**ALE frames before a held ARQ frame.** On Har on 2026-12-02 (choice 6) an ARQ frame was ordered under the link's
claim at 14:29:48.543, Har's ALE frame on the same link came 174 ms later and was refused, "the radio is keyed under
the claim", and the link failed. The ARQ frame then came back from draws-send at 49.351, exit 4, no go before PTT on:
nothing was keyed. A frame that never reached the air took the link down. 141B owns the link: its frames run on
its own timers (Twr, Twa) and keep the link up, while 5066 rides the link and recovers a lost frame by ARQ
(`ack_wait_ms`, "Not bound by Twr", below). So an ALE frame goes first over an ARQ frame that is only held, and two
frames are still never on the air at once:

- The claim's `keyed` still means a frame is with the PTT owner, ALE or ARQ, and every check that reads it is
  unchanged (the release waits, the busy check, own transmission, a message's ride). An ARQ order also marks the
  claim `arq_held` (its number) until the owner answers: held by the owner, not known on the air.
- An ALE frame (ale-link's `TX`) under a claim keyed only by a held ARQ frame passes the frame checks but that one,
  and the ARQ frame is withdrawn as at the link's end ("A frame held at the link's end", above): gale-key's
  `radio` report names no claim for it, and on Har its go file goes, so the Pi's go? is answered stop. The ALE frame
  is not ordered yet: the PTT owner serves one order at a time (gale-key; on Har draws-txwav's lock, where a second
  send while one runs exits 1, "may have gone out", and stops every send), so it waits for the owner's answer to
  the ARQ frame (`ale-frame-waits`, then `ale-frame-waited` with `wait_ms`). ale-link holds a frame on the air until
  `TXDONE` or `TXFAIL` (docs/ale-link.md), so its timers count from the frame's real end. The wait is the rest of
  the ARQ order up to its go? and the stop: on Har the order to PTT on is 240 to 397 ms ("The radio path's
  turnaround", below), so an ALE frame that comes just after an ARQ order waits up to about that, plus draws-send's
  exit. In the run above it would have waited at most 634 ms, to draws-send's answer at 49.351.
- The owner answers not keyed: the ARQ frame is `cancelled`, the node told D, as at a link end, with why
  `withdrawn before PTT on: an ALE frame on the link goes first` and `withdrawn_at`. The ALE frame's checks are made
  again and it is ordered at once.
- The owner answers keyed: the ARQ frame was past its go? (on Har) or gale-key's check before PTT on when the
  withdrawal came, so it was on the air. The ALE frame is refused, as before: "the radio is keyed under the claim".
- One ALE frame waits at a time. A second, an ALE frame under a claim keyed by an ALE frame, and an ARQ frame under
  a claim keyed by either, are refused as before. A refused ARQ frame is told D, and the node's ARQ resends it.

Choice 6's 6b and 6c read each station's keys against the first link end it stamped after the link up, and fail on
any key that started after it (tools/ale_leg.py `arq_link_end_gate`). T1's ARQ case 10 holds the called station's
ACCEPTED with `arq_test_hold` while the caller's BOOK ends the link. That request is `--test-fakes` only: it holds
the next transmission the gate passes on the channel air for its spec of seconds, one frame. T2's `arqdrop` check
fails a station where it is set, or holds a frame.

Every passed transmission tells ale-link the link has traffic (ACTIVITY, at most once a second), so Twa starts over.
On the radio air it is told when the gate passes the transmission and again when its key is over, so a build and key
of several seconds never lets Twa run out under it (choice 6b, 2026-12-02: told only at the key's end, Twa ended the
link 30 s after the key before, mid-key). On slow modes the controller also reports activity during live modem
reception and while a transmit order is outstanding (up to the audio duration), only for the same link claim.
This keeps Twa from expiring before the decoded frame or key completion arrives.
The radio path keys through the single PTT owner, with the same busy check and own-transmission handling as the ALE
answer (the air, below). 5066 has no separate path to PTT. gale-key's own check of an order under `ale`
(`ale_answer_check`) reads only the form of `ale_answer` (this station's own address and the peer). The check that
such a frame answers the linked station is the gate above.

**What it hears.** A D_PDU reaches the node only from the linked station's node to this one, while the link is up.
A frame from a third station, or one heard with no link, is dropped before the node, so it draws no answer.

**The air.** `s5066-air` in `gale-rx.conf` names it. With neither value below, a transmission is refused, and
nothing else keys it.

- **`radio`, on the stations** (step 3 of the ARQ order; `--fresh` sets it with `s5066-node` and `appa-tx-spool`).
  ARQ goes through MIL-STD-188-110D Appendix A in both directions (Alex, 2026-12-01), with no 110A WAV-path fallback.
  - *Transmit.* gale-rx is the Appendix A transmitter's only DTE (`docs/appa-tx.md`): `appa-tx`, 127.0.0.1:3400 by
    default, the port its units give, and `appa-tx-spool`, their `--tx-out` file. Each transmission the gate passes
    goes, one at a time, through `appa_tx.build_burst` to a WAV in ale-link's outbox (`arq-<pid>-<n>.wav`): gale-key's
    outbox on Gangleri, the unit spool on Har. An `AppaTxError` refuses it.
  - *Keying.* The WAV is then ordered as ale-link's frames are, under the link's claim. It passes the same frame
    checks (`ale_ctl` `frame_refusal`): the claim granted and not keyed, the radio on its channel, the table, the
    tuner and the outbox. Then it goes to the one PTT owner. On Gangleri that is gale-key: kind air, with control
    local, or automatic under `ale` with `ale_answer` naming the linked station. On Har it is draws-send, under
    `unit_call_gate` for the station that called and `unit_ale_gate` for the station that answered.
  - *Own transmission.* The claim is keyed for the whole key, so `own_transmission` and the busy check see it, as
    for an ALE frame. The link is re-read when the burst is built, and a frame whose link has ended is cancelled
    there or wherever it is held ("A frame held at the link's end", above).
  - *D.* The node is told D when the key is over, keyed or not. One that was not keyed counts as lost on the air.
  - *Receive.* A burst live-110a decodes on the link's radio that is not our own transmission and holds D_PDUs goes
    to the node, as carrier on, its D_PDUs, then carrier off. The receive filter and the test drop below apply to
    it. It never goes to the core. A burst that starts with the D_PDU sync (0x90 0xEB) but holds no D_PDU that
    deframes (its header check fails) is withheld (issue #96): it goes to neither the node nor the core,
    `status.arq.rx` records it as `withheld: ...` with its size in `bytes`, the controller logs `arq-withheld`, and
    gale-rx logs the live burst `to` `withheld` with the reason. The core's own U_PDUs never start with 0x90: its
    frames start with SOH, its pieces with `PS`, and its plain text is ASCII. Any other burst with no D_PDU goes to
    the core as before. The scanner's capture listing
    (`tools/modem_verdict.py`) keeps the same rule: a payload that starts with the D_PDU sync is withheld, never
    listed, so the core never takes the link's bursts late as air heard now. live-110a hands a burst over
    whole, after its end, so the node hears no carrier while a far burst is still arriving. Its waits cover the
    whole burst; this is measured in "The radio path's turnaround", below.
  - *The EOM pattern* (issue #89). A transmission whose bytes hold the 110A EOM bit pattern (4B65A5B2, at any bit
    offset) is refused before it is built, logged as `arq-eom`, and told D as lost. The far modem would end the
    burst there, and a resend carries the same bytes. So the node's ARQ gives up at `link_timeout_ms`, and the core
    gets the node's reject, with a reason, never a silent cut.
- **`channel:127.0.0.1:PORT`, on the T1 stand.** A side of `build/s5066-channel` (docs/s5066-node.md, "The simulated
  channel").

**The radio path's turnaround** (measured 2026-12-02 on saga and from Har's own log, read only). The figures below
are for the gale-rx path and do not depend on the waveform's timing inside the burst.

| What | Measured | Source |
|---|---|---|
| The transmitter's WAV, lead and tail of silence | 0.200 s and 0.200 s | `appa_tx` through `m110_lan`, an ACK-ONLY, a CAS-1 REQUEST and 3 x 200-byte DATA-ONLY |
| Its level | peak -6.00 dBFS, RMS -12.41 to -12.42 dBFS | the same; gale-tx's burst of the same ACK-ONLY: peak -6.00, RMS -12.43 |
| Its build, hand-over to WAV | 0.054 s (ACK-ONLY, 1.6 s of audio) to 0.31 s (654 bytes, 10.6 s) | the same |
| Har, order to PTT on | 240 / 315 / 397 ms (min / median / max) | Har's last 60 held-player sends, `unit_times` |
| Har, PTT on to play start | 113 / 209 / 213 ms | the same |
| Har, play end to PTT off | 119 / 121 / 124 ms | the same |
| Gangleri, gale-key's order to audio | 255 to 330 ms | "Keying inside 141B timing", above |

- *Lead.* The WAV's 0.2 s lead plays after PTT on and after the Pi's own play start, so the first symbol leaves
  0.41 s after PTT on at Har's median and 0.31 s at its least. No part of the preamble is keyed before the radio
  transmits.
- *Tail.* PTT drops about 0.32 s after the last symbol: the 0.2 s tail and the 0.12 s after play end.
- *Not bound by Twr.* A 5066 frame is not an ALE frame, so 141B's Twr (10 Tw, 1306.7 ms) does not bind it. ARQ
  starts only once the ALE link is up. The node's own answer wait, `ack_wait_ms` 9000, binds it instead.
- *Har's answer, from Gangleri's D.* Counted at the maxima above, its signal starts about 2.6 s after Gangleri's
  D (inference from those figures, to be confirmed by leg 6c):
  - Gangleri's signal ends about 0.25 s before its D: the 0.2 s tail and gale-key's reply;
  - Har's carrier falls about 0.45 s after that: live-110a's NO CARRIER and the RTP path;
  - `rx_guard_ms`, 1.5 s;
  - 0.05 s to build;
  - 0.40 s to PTT on, then 0.21 s to play;
  - the 0.2 s lead.
- *Its decode.* A 1.2 s ACK-ONLY then reaches Gangleri's node, 0.45 s after its end, about 4.2 s after Gangleri's
  D. That leaves about 4.8 s of the 9 s wait.
- *Gangleri's answer, from Har's D.* It is quicker by about 0.3 s, since gale-key's lead is shorter.
- *Measured each run.* Choice 6's leg 6c prints each turnaround against the ACK wait (`status.arq.turnarounds`: our
  key's end to the far burst's carrier, by its sample time), and fails on any over it.
- *Which turnarounds count* (issue #91). A key is paired with the next far burst only when it owed an answer (it held
  data, a PHYSICAL LINK REQUEST or ACCEPTED, a FULL RESET CMD or a BREAK). An ALE end and a new claim clear the
  pairing, so no turnaround spans two links. Each turnaround gives its key's end (`key_end_at`).

**The test drop.** On the receiving station, after the demodulator and before the node, one chosen D_PDU is discarded.
`data3` drops the 3rd data frame of the first message on a link, on its first reception, and `data3x2` drops it twice.
`ack1` drops every ACK-ONLY in the first burst that carries one, and `ack1x2` does the same in the first two such
bursts. `break1` drops the first PHYSICAL LINK BREAK heard on each link (`break1x2`: its first two), so the far end of an end key never gets it (the T1 stand's
far-TWAS case). Choice 6 sets it on gale-rx's control socket (`{"cmd":"arq_test_drop","spec":"data3"}`, and an empty spec
clears it). It lives in memory only, so a restart or a deploy clears it. The T1 stand sets it the same way, or with
`arq-test-drop` in its own `gale-rx.conf`. T2 fails a station while a drop is set (its `arqdrop` check).

**Fixed radio transmit mode.** `s5066-tx-mode` in `gale-rx.conf` is empty by default. It accepts
`75S`, `75L`, `150S`, `150L`, `300S`, `300L`, `600S`, `600L`, `1200S`, `1200L`, `2400S`,
and `2400L`. Invalid settings are refused at startup. Send `{"cmd":"arq_tx_mode","mode":"600L"}`
on the control socket to override it in memory. Send an empty `mode` to clear the override.
Restarting the controller also clears it. Each 5066 radio burst uses the request mode first,
then the configured mode, then DRC if enabled, then 600S. A fixed mode suspends DRC while
it is set. The receiving modem detects the mode from the preamble.

**Status.** `status.arq` holds:

- whether the node runs, and why not;
- `tx_mode` with the fixed `setting` and its source in `from` (`"request"` or `"conf"`), both null
  when there is no fixed setting;
- the link it may use, its role, and CAS-1's set-up on it (`setup_ms`, PHYSICAL LINK REQUEST to FULL RESET ACK);
- the air (its kind, `radio` or `channel`, and whether it is ready) and the test drop, with the D_PDUs it dropped;
- for each transmission, its D_PDUs (type, sequence number, kind), the gate's verdict, its control and standing;
- the receive filter's verdict on each D_PDU heard, and each burst withheld for the sync with no D_PDU that
  deframes (`rx`, `result` `withheld: ...`, `bytes`; issue #96);
- the physical link at each peer (`physical`: state, the claim it was made under, since when), the end key's BREAK
  under way (`breaking`) and its results (`breaks`), and each ALE end's local break (`link_ends`);
- the bursts heard (`bursts`: carrier, by sample time, to hand-over), from which choice 6's 6b measures the air,
  with this station's own keys, from the link up to `r`, or to the first end in `ale_ends` after the link up when
  that was stamped before `r` (issue #94): quiet after the link has ended is not the link's;
- resends (sequence number, the wait since the first try, and since that try's key end, `after_key_end_s`),
  refusals, and turnarounds (on the radio, `basis`
  `carrier`: from our key's end to the far burst's carrier by its sample time, and `delivered_ms`, when the burst
  reached the node);
- each request and its answer;
- each ALE end this controller saw (`ale_ends`), each key's start (`key_at`), a frame cancelled at the end
  (`result` `cancelled`, `cancelled_at`), and a key that ran across it (`link_end_at`);
- the T1 stand's hold (`test_hold`: its setting, and whether a frame is held).

`status.linked[].arq` is the core's switch. The controller also checks the current claim at submission.

**The records come only when asked.** The plain `{"cmd":"status"}` carries the node's state above (running, the
link, the air, the test drop, `physical`, `breaking`, `test_hold`) and `"history": false`, and none of its records:
`ack_timeouts`, `requests`, `tx`, `rx`, `refused`, `resent`, `turnarounds`, `bursts`, `breaks`, `ale_ends` and
`link_ends` (`arq_ctl.HISTORY`). `{"cmd":"status","arq":"history"}` adds them, with `"history": true`; choice 6 and
the T1 stand read them that way. The core reads at most 64 KiB of a controller reply, up to its newline, and reads a
reply with no newline in that as no answer ("the controller didn't answer within 5000 ms"). The records, kept to their
bounds, are larger than that on their own: on 2026-12-03 both stations' status passed 64 KiB after choice 6's reverse
ARQ leg, and the core's `ale_calls` and MAIN reported a controller that was answering as stuck. The core reads none of
the records.

**FCC 97.221 (for later on-air work).** An amateur station under automatic control may send data only when it answers
a station under local or remote control. Outside the automatic-control subbands, its signal is limited to 500 Hz,
which a 5066 waveform exceeds. The gate above keeps the station that answered to answers only. The bandwidth limit
needs the automatic-control subbands, or a control operator, before ARQ goes on the air. None of this affects testing
on the dummy load.

## The send sequence

For each message accepted on SIS. Steps 1, 2 and 5 to 10 are Data link, steps 3 and 4 are
Physical, and step 6 hands down to gale-key (Physical).

1. **Check against the table.** These checks run when the message arrives and again before the
   tune. The service is the socket's, and the channel is the controller's choice (part 3):
   - the service has a table, and the table has `transmit`;
   - the channel is in the channel table, and its service is the send's;
   - the channel's mode is the table's `default_mode`;
   - the passband (`passband_hz` above the USB dial) lies inside `bands_hz` and
     `data_segments_hz`;
   - on SAP 14 (automatic), it also lies inside `auto_segments_hz`, and a mode is granted for the
     service;
   - with `station_id` set, a call is in `identity_file` that matches `call_pattern`.

   A failure refuses the send, and the reason names the rule.
2. **Claim** a radio at the service's `operator` priority, or `automatic` on SAP 14. The send
   waits in line, and `status` says why. If it cannot get the radio within `send-wait-s` (60 s),
   or within the message's TTL if that is shorter, it is refused: "the radio was not free".
3. **Tune** from the channel table, as `tune` does: frequency, DIG, frequency, read back.
4. **Read back** once more. The dial and mode must equal the channel's. A mismatch refuses the
   send, and the claim moves on.
5. **Check again**, step 1, against what was read back.
6. **Order gale-key**: `key` with kind `air`, `wav` (the burst the controller built),
   `wav_sha256`, `service`, `channel`, `control`, `final` and `claim`, with no token.
   `wav_sha256` is the sha256 of the WAV, in hex, which the controller takes once, as soon as
   gale-tx has built it: gale-key keys those bytes or refuses the order [2]. A WAV the controller
   cannot read then is rejected with reason 0, and no order is sent without the hash. SAP 13 is control `local`. SAP 14 is
   control `automatic` with `standing` naming its mode, as gale-key's standing order is today. The
   TTL is checked once more here: a message whose TTL has run out is rejected, not ordered. gale-key runs its own gates (below).
   Just before PTT it asks `radio`, and it keys only when the dial, mode, channel, service and
   claim are the order's. With a tuner fitted, the order waits for `tuner_pre_tx` ("The tuner").
7. **The key result.** gale-key keys, writes its result file beside the WAV and replies when the
   key ends. The controller answers the message on SIS: the local transmission indication for `keyed`,
   `S_UNIDATA_REQUEST_REJECTED` for anything else. `status.last` shows it.
8. **Release** the claim. The burst's files (the WAV wherever gale-key left it, and its result
   file) are removed from the outbox once the message is answered. At start, the controller's own
   burst files older than any key are removed. Nothing else in the outbox is touched.
9. **Return to the schedule.** The controller tunes to the schedule's current target, or to the
   park channel.
10. **Retry a deferred retune.** A schedule tune point that fell during the claim is applied now,
    not at the next scheduled point.

The claim replaces the 1 s "is gale-key keyed?" question as the arbiter between the schedule and a
send: while a claim is held, no schedule tune moves the radio. The question itself stays as a
second guard before every tune (`tools/gale_rx.py`, `keyer_guard`), until gale-key takes orders
only from the controller (stage 1, item 4). Until then the core can still order gale-key
directly.

**No back door.** The hand-written `park.override` file is retired: it is never read, and one
left on disk is logged once. Every tune passes the table, and a park is named in its own service.
A park dial that names no USB channel of a service with a table is not tuned: the radio is left
where it is.

## Priority (Data link)

The priority numbers are read from the tables (`docs/services.md`, "Priority"). Each radio has one
line of claims:

- A service's receive schedule competes at its `priority.radio`. A send competes at its
  service's `priority.operator` or `priority.automatic`.
- The highest number goes first. Equal numbers go in arrival order.
- A granted claim is never taken back for a higher one. It runs until it is released, until it
  reaches `hold_s`, or until its key ends. A key is never cut for priority.
- A schedule slot whose number is equal to or higher than the first waiting claim's keeps the
  radio until the slot ends: the slot was there first. A lower slot yields at once, and its tune
  is deferred and then retried (step 10). A park yields at once.

## The tuner

Physical and Data link. The tuner daemon is told the channel by the controller's sequence (#18
section 2, "What the others become"). After each tune that set the radio and read it back, for
any service, the controller tells the tuner daemon itself, on the daemon's local socket
(`docs/ldg-tuner.md`, section 5, protocol `ldg-tuner/1`):
`{"cmd":"tuner_channel","args":{"freq_hz":N,"ant_rx":P,"ant_tx":Q}}`. The dial is the tuned row's
of the controller's own channel table; `ant_rx` and `ant_tx` are that row's (the channel table's
optional columns, above), else 1 and 1, the daemon's default. A dial outside the daemon's 1.8 to
54 MHz is not sent. The request carries the frequency only to that local socket: it is never
logged, never on a command line, and the daemon's reply carries none.

- **Settings** (gale-rx.conf): `tuner-socket`, the daemon's socket (default
  `$XDG_RUNTIME_DIR/ldg-tuner/control.sock`, the daemon's own default). With no socket there,
  nothing is told and nothing waits: a station without the daemon tunes as before.
- **In the sequence.** The request runs in a child, one at a time, the latest tune's replacing
  any still pending. Nothing keys while it runs: the tuner moves its relays only with RF off.
  The daemon can take 30 s; a request not answered in 40 s, refused, or to a socket that does
  not answer, is logged by its code (`tuner-channel ok=False why_code=...`), and the tune stands.
- **Around every key** (`docs/ldg-tuner.md`, 5.7). With a tuner fitted, which is a socket at
  `tuner-socket`, every on-air key the controller orders is bracketed: a message's burst, a
  5066 frame, an ALE frame and the `first_on_air` step, through gale-key or draws-send.
  - **Before**, with RF off, `tuner_pre_tx`. The key is ordered only when the daemon answers `ok`
    with the channel's `ant_tx`. Any refusal, any error and no answer all mean no key, also on a
    channel with one port for both: 5.7 step 1 says not to key without `ok`, and a port last
    moved by the operator or at power-up is not the channel's. The send is rejected, the ALE
    frame fails or the step is refused with `the tuner did not confirm the transmit antenna
    (<command>: <code>: <the daemon's reason>): not keyed`, and `tuner-pre-tx ok=False` is
    logged. A message's time to live is checked again after the wait.
  - When the daemon has not accepted the channel's own `tuner_channel` (it failed, timed out or
    the daemon was restarted), it is sent again first, so the daemon never switches to another
    channel's port.
  - **After** the key's answer, `tuner_post_tx`. On `refused-keyed` or `busy` it is tried 8
    times, 0.25 s apart, doubling to 4 s. A return that still fails is logged (`tuner-post-tx
    ok=False`: the receiver may still be on the transmit antenna), shown as `status.tuner`
    (`since`, `why_code`, `why`), and asked again every 10 s while no key holds the tuner. A
    `tuner_channel` that the daemon accepts clears it. A stop waits up to 10 s for a key under
    way, so that its return runs; a key longer than that leaves the return to the next tune.
  - The commands run in the thread that orders the key, one key at a time. The controller's loop
    never waits for the tuner.
  - **After the wait, before the order.** A radio head has no gale-key, so each of its gates is
    made again: EMCON, the dummy-load interlock, the standing grant, a halted send, the shutdown
    mark, the burst's sha256, an ALE frame's own refusal and slot, and an ARQ frame's go file.
    A claim released during the wait, or a message's time to live run out, keys nothing. On
    either PTT owner, a controller that is stopping orders no key.
  - **An order that reaches gale-key while the controller stops** is refused there: gale-key asks
    the controller for the radio just before PTT on, and gets no answer once the loop has left
    (`not keyed`). A key past that check is not recalled by the stop.
  - **The bench step** keys on the port the channel receives on, as `tuner_channel` left it
    (the dummy load): neither command is sent. It is refused only while an earlier return is
    owed and cannot be made. The tune walk keys through that step, with the daemon stopped.
  - **What it costs.** With one port for both, the daemon sends nothing to the tuner: the cost
    is two socket exchanges and a wait for a meter poll under way. With two ports, each of
    `tuner_pre_tx` and `tuner_post_tx` switches a relay and recalls, about 1.5 s with a stored
    memory (the driver's timing constants; not measured on a tuner). A recall is needed on
    every switch, and the port does not stay on `ant_tx` between frames, because the station
    receives there. So **two-port channels cannot meet the 141B answer windows**: ALE answers
    inside Twr, RLSU replies and slotted responses ("Keying inside 141B timing"). Antenna
    switching has no clause of its own in MIL-STD-188-141 or STANAG 5066.
  - With `tuner-via-core = yes` the core tells the daemon the channel: the controller sends no
    `tuner_channel` to it. It still checks the port `tuner_pre_tx` names against the channel's row of
    its own table in force (1 when the row gives none): another port, or a channel the table does
    not give, keys nothing.
- **A tune is a transmit, and the controller orders it only as the bench step's key.** The tuner
  daemon's own `tuner_tune` is always refused on a real port. A tune runs only from
  `tools/ldg_tune_walk.py`, on the carrier of the bench step this section's steps run: 1000 Hz for
  5 s into the dummy load (ANT1), with DUMMY LOAD confirmed. The walk opens the daemon's port
  itself, so the daemon is stopped for it, and the controller's `tuner_channel` goes unanswered
  while it runs. Power is checked by the tuner's forward reading under the carrier. No CAT read
  checks it: the FT-897D's output power is set on its panel only (20 W), and no CAT command sets
  it (`docs/ldg-tuner.md`, section 1).
- **The forward through the core, one release.** `tuner-via-core = yes` sends the channel's
  label to the core's `tuner_channel` instead, as stage 1 did (core `docs/api.md`, "Tuner"; the
  core records it as a departure). Default `no`. It goes after this release.

## Radio drivers (Physical)

Each radio the controller drives by CAT is driven by its protocol family's driver, with the
settings of its own data file (decision D16 [1]). The families are in the controller's own code,
`tools/radio_drivers.py`. No radio.dll and no compiled plug-in sits in the path that controls a
transmitter. Adding a radio of a known family is adding a data file and a row.

| Family | Radios | Frames |
|---|---|---|
| `yaesu-5byte` | FT-817, FT-857, FT-897 | Four parameter bytes and an opcode. gale-rx's FT-897D CAT code, moved unchanged in what it sends [10] |
| `icom-civ` | Icom CI-V radios | `FE FE <radio> <controller> <command> [<sub>] <data> FD`, frequency in BCD, least significant pair first, `FB` acknowledges and `FA` refuses [11] |
| `kenwood-ascii` | Kenwood and compatible Elecraft models | `FA<11 digits>;`, `MD<n>;`, optional data mode `DA<n>;`. `?;` refuses [11] |
| `kenwood-om` | TS-890S, TS-990S | `FA<11 digits>;`, `OM0D;` for upper sideband data and `OM0;` to check it. No sub-band or separate data command. |
| `yaesu-ascii` | FT-991, FT-991A, FTDX10, FT-891, FT-710 | `FA<9 digits>;`, `MD0<c>;`. `?;` refuses |
| `icom-pcr` | IC-PCR1500/PCR2500 | Receive-only. The radio acknowledges a set with G000 and cannot report its dial. |

**Every family with readback sets, reads back and compares.** A tune runs the data file's tune order
(frequency, mode, data-mode set-up, in the order that radio needs), then reads the frequency and
mode back. The controller compares them with what it set. A mode reads back as DIG only when its
code and every data-mode set-up read back as set. For example, an IC-7300 left in USB with data
mode off reads back USB, and the tune fails. A read back that differs stops CAT on that radio until a restart
(CAT-DESYNC), as on the FT-897D.

**One write, one guard, for every family.** `Driver._write_frame` is the only code that writes
to any radio's port. Its first act is the 0xBE guard of `tools/cat_guard.py`, then the family's
allow-list. A family's allow-list holds only the frames the data file names, and its keying
commands are refused in code, whatever a data file says: Yaesu 5-byte opcode 08 (PTT on) in any
byte position, CI-V command 1C, and ASCII `TX`, `RX` and `VX` (VOX). The controller never keys.
PTT stays the hardware line, through gale-key. Ports are opened with RTS and DTR low.

**One data file per radio**, `plans/radios/<file>.json`, installed in
`/etc/greybeard-ale/radios/`. It holds exactly:

| Field | What |
|---|---|
| `version`, `model`, `family` | 1; the radio's model; one of the families above |
| `tested`, `tested_on` | `true` with the hardware it was tested on, or `false` and `null`. A radio with no one to test it on real hardware is marked untested |
| `address` | The CI-V address, as two hex digits; `null` for the other families |
| `baud`, `stop_bits` | The port's rate and stop bits (8 data bits, no parity, no flow control) |
| `modes` | The station mode (DIG only: all digital traffic is USB) with the radio's mode code and its data-mode set-up: each a command to set it, one to read it and the reply expected |
| `read_modes` | The radio's mode codes by name, for what a read back reports |
| `tune_order` | `freq`, `mode` and `data` steps in the order the radio needs. The FT-897D's is frequency, mode, frequency again (`docs/rx-scheduler.md`, "Tune order") |
| `settle_s` | `resync_idle`, `ack`, `reply_quiet`, `reply`, `write` and `after_set`, in seconds |
| `quirks` | The family's own: the 5-byte acknowledgement byte and mode mask; the CI-V controller address and frequency length; the ASCII frequency length |
| `sources` | Where each value comes from, and for an untested radio the document that would confirm it |

No data file holds a frequency, a call or a serial number: the loader takes exactly these fields.
See the [PC-ALE-PAL model list](radio-install.md#pc-ale-pal-models) for how DIG maps to each radio.
The FT-897D and PCR2500 files record hardware tests. All other files are untested. The installer
reports each file's hardware status separately from the family's transmit eligibility.

**Ports.** The radio the schedule drives is the SCU-17's interface 00, checked by its sysfs
identity and pinned serial number, as before. Another CAT radio's port is `cat-port.<radio>` in
`gale-rx.conf`, a `/dev/serial/by-id/` link to a USB serial tty. The controller opens it at
start, reads it once, and sets nothing until a claim tunes it. With no port, or a radio that does
not answer, its `status` row says why, and the controller tries again every `cat-retry-s`.

**A receiver is a row.** A second receiver driven by CAT is a row with driver `gale-rx`,
`transmit` false and its `driver_file`. A receive claim takes it before the transmitter, `tune`
under that claim sets and reads it back through its driver, and `status` reports it, by label and
service, in the shape of every other row: the core and the kiosk need no change (stage 2's
done-when, `tests/test_radio_drivers.py`, `SecondReceiver`).

## A radio head: the 857Draws unit (Physical)

The 857Draws unit is the Pi 4, the DRAWS hat and the FT-857D. Alex, 2026-11-29: *"har will use
the 857Draws unit as its radio"*. It is the radio head below the modem (roadmap, D17). Its side is
phoenix_nest_mars `stations/draws-pi/README.md`. The controller reaches it only through the unit's
own helpers, whose command lines and exit codes are frozen. The controller orders, and only the Pi
writes to the radio. The driver is `tools/radio_head.py`.

**Its row.** It has driver `draws-unit`, ptt `draws-send`, `driver_file` null, `hfChannelType`
simplex, transmit and receive true, and modes `["DIG"]`. The loader refuses any other values on
such a row. A `draws-unit` row counts against the one-transmitter rule. It is the radio the
controller keys, and the radio its schedule drives. Har's table is `plans/radios-har.json`,
installed as `/etc/greybeard-ale/radios.json`.

| The controller's step | For the unit |
|---|---|
| Tune (send sequence, steps 3 and 4) | `draws-setfreq HZ DIG` on the Pi, over ssh, reached the way the unit's helpers reach it. The command sources the unit's settings file (`draws-upstream-env`, default `~/.config/draws-station/upstream.env`: `DRAWS_PI_HOST`, `DRAWS_PI_SSH_OPTS`) and runs `ssh -T -o BatchMode=yes HOST 'read -r hz && exec draws-setfreq "$hz" DIG'`. With DIG the Pi sets the dial, then the mode DIG by CAT (the radio's one set-mode frame), then the dial again, the FT-857D's tune order. Mode is part of each channel's setup, set by CAT (D12; Alex, 2026-11-29: *"you can set that thru cat"*). DIG MODE USER-U stays the operator's panel setting, and no menu is written. The dial goes on ssh's standard input, never on this host's command line. The read back is draws-setfreq's own `f` and `m`, taken inside the Pi's transmit lock, and `PKTUSB` reads as DIG. The order is bounded at 9 s, within the 10.9 s the recorder's pipe holds |
| Read back again (step 4) | The unit has no read-only order, so the read is the read back of this tune. A radio head is therefore set again on every tune: the "already there" shortcut is skipped |
| gale-key's keyed guard before a tune | None. The guard is draws-setfreq's own: exit 6 while a transmission runs, exit 7 while the PTT line is high or cannot be read |
| A dial off the unit's authorised list | draws-setfreq exit 8: the tune and the send are refused, and the dial is not changed |
| A read back that differs (exit 4, 5) | As for any radio: CAT-DESYNC, and no tune until a restart |
| Order the key (step 6) | `draws-send WAV`, from a thread. The burst is in the controller's own spool, `PRIVATE/unit-tx` (0700). The WAV is checked against the sha256 taken when it was built, and draws-send then checks the Pi's copy against the file. Before the claim, the controller appends the station ID to the WAV (below, "What the controller does in gale-key's place"). Just before draws-send it asks the core for EMCON and reads the dummy-load interlock back from the Pi (below, "The dummy-load interlock"). |
| The key result (step 7) | Exit 0 on a non-ARQ send produces the local transmission indication. Exits 2, 3 (no `tx-enabled` on the Pi) and 10 (the copy failed) are rejected as not keyed. Every other exit, 11 or 1 for example, means the burst may have gone out |
| May have gone out | **No SIS answer.** `status.last` says `unknown`, with the sentence, and the core settles the message as "result unknown: check the log before resending" (core `docs/api.md`, "Transmit: written, then sent"). It is never sent again. No send goes to the unit until gale-rx is restarted, after a person has checked the radio and the Pi. Departure from part 3's "exactly one confirm or reject": a reject would say "not keyed", and that would not be known |
| Automatic sends (SAP 14) | Refused. No gale-key holds a standing grant for this radio |
| `radio` (gale-key's request) | Refused: no gale-key keys a radio head |

**The dummy-load interlock (Physical, with Network management).** The unit's gate is the Pi's own
`TX_ENABLE_FILE` (its `/etc/draws-station/station.env`, `/etc/draws-station/tx-enabled` as the
unit's checklist installs it): draws-txwav keys only while it exists. The controller writes it on
the dummy-load step, and only then, so it is the root-held approval of gale-key's
`DUMMY_LOAD_CONFIRMED` [2, "Files"], kept on the Pi. Its rules are gale-key's:
- **The file.** It holds gale-key's interlock lines, `KEY = VALUE`, one per line, in this order:
  `marker = DUMMY_LOAD_CONFIRMED`, `radio = ` the unit's radio-table name (`draws857`), `host = `
  the attesting terminal's short host name (`socket.gethostname()` up to the first dot, lower
  case), `date = ` the UTC day, `written = YYYY-MM-DDTHH:MM:SSZ`, `attested = agent`,
  `by = kiosk step`, `antenna = ` the antenna setup's hash [2, "The dummy-load interlock"], here
  of the unit's radio-table row. It names no call and no frequency. `tests/fixtures/draws-tx-enabled.txt` is
  an example of it, field for field, and is the format the Pi-side check follows.
- **Written as root.** Over the same ssh as the tune (the unit's `upstream.env`), with `sudo -n`
  on the Pi, as draws-chanload writes the channel list: a temporary file from `sudo -n mktemp` in
  the file's directory, the lines on ssh's standard input through `sudo -n tee`, `sudo -n chmod
  0644` (mktemp makes 0600, and draws-txwav runs as the station user), then `sudo -n mv -f` onto
  the name. The file is root's and writable by no one else. The path is the Pi's
  `TX_ENABLE_FILE`, read on the Pi from its station.env, so the controller and draws-txwav name
  the same file.
- **Believed** only as gale-key believes a marker: a plain file, not a link, owned by root and
  writable by neither group nor other, naming `DUMMY_LOAD_CONFIRMED`, this radio and this host,
  written no more than 300 s in the future, and naming the antenna setup the station's tables give
  now. It has no age limit and no day limit (Alex, 2026-11-30: it "stays in force until the
  operator clears it or the antenna setup changes"); the `date` line is still written, for the
  Pi's own check, and not read. The controller reads it, its owner and its mode back over ssh,
  with `sudo -n`, and reads the radio table and the channel table of record again on every check.
- **Void.** The controller removes the file (`sudo -n rm -f`) as soon as it no longer holds: when
  the antenna setup changes, and whenever a read finds one it does not believe (a file made by
  hand, or one written before the antenna setup was recorded, included). The clear step removes
  it too. At start it reads the file and removes it the same way. It reads it
  again every 30 s while one is there, and every 300 s while none is.
- **Every key needs it.** Just before draws-send, the controller reads the file from the Pi again,
  and refuses the send unless it holds: "the dummy-load interlock does not hold (WHY): nothing was
  keyed". A read that fails refuses the send the same way. A dry run (below) contacts nothing and
  does not ask.
- **Confirming it again** is the dummy-load step again: the file is written anew, with the
  antenna setup's hash as it is now.
- **The Pi's own check.** draws-txwav (core repository, `stations/draws-pi/bin/draws-txwav`,
  phoenix_nest_mars#5 and #6) checks the file's owner, mode, marker, radio and host, and that
  `date` and `written` are well formed and on the same day as each other. It reads no clock (#6
  dropped its 1 h, same-day and skew checks). A draws-txwav installed on the Pi before #6 still
  refuses a file over 1 h old or not written today (UTC), until the unit's helpers are installed
  again. It ignores the `antenna` line. If gale-rx is not running when the antenna setup changes,
  the file stays until gale-rx starts again, and a draws-send run by hand in that time keys.

**Held-open ssh** (Alex, 2026-12-01). With `draws-ssh-hold = yes` in `gale-rx.conf`, every order
the controller gives the unit runs ssh through `tools/draws_ssh_held`: the tune, the DUMMY LOAD marker's
reads and writes, and draws-send's copy and send order. The controller sets `DRAWS_SSH` to it, and
draws-send and the controller's own ssh both run `${DRAWS_SSH:-ssh}`, so nothing on the Pi and
nothing in the unit's settings file changes. `--fresh` sets the key (`deploy/stations/har.map`, the
key line).
- **One master.** The file adds `ControlMaster=auto`, `ControlPath` and `ControlPersist` before the
  caller's own options. The first order after a start opens the master, and the orders after it
  reuse it. A socket left by a master that died is replaced by a new master.
- **The socket.** `gale-rx-draws.ssh` in the service user's `XDG_RUNTIME_DIR` when that is set and is
  a directory, else in the controller's private store (0700). Never under `/tmp`, `/var/tmp` or
  `/dev/shm`. Its directory must be the user's alone, and the path short enough for a Unix socket with
  the 17 bytes ssh adds while it binds.
- **How long it stays.** `draws-ssh-persist` seconds after its last session, 900 by default (60 to
  86400). The DUMMY LOAD marker's reads, 30 s apart while the file is there and 300 s apart otherwise, keep
  it open between sends.
- **Plain ssh, never a refusal.** ssh fails outright (exit 255) when the socket's directory cannot be
  used, and on draws-send's send order that would read as "may have gone out". So where the
  directory cannot be used, the file runs plain ssh, and so does every order the controller gives.
  A master that cannot open leaves each order to connect on its own.
- **Status.** `status.unit_ssh` is `{"configured", "held", "why"}`. `held` is true when a master was
  running at the check after the last send (`ssh -O check` on the socket, which reaches nothing on
  the Pi), false when the orders go over plain ssh, and null before the first check. `why` says why
  they are not held. Each send's `unit_times` carries `ssh`, `held` or `plain`. The preflight reports
  `ssh_hold`.

**Dry run.** `draws-dry-run = yes` in `gale-rx.conf` runs draws-send with `DRAWS_DRY_RUN=1`.
draws-send prints the orders it would give and contacts nothing. The send is rejected with "dry
run ... keyed nothing", and the log line `unit-send` says whether the sha256 draws-send would
compare is the burst's (`dry_sha_ok`). The tune is still real: setting the dial keys nothing.
The dry run is a host setting for dev work, not part of the gate. The gate is the dummy-load
interlock above. While it is `yes`, `steps` says so in `note`, and nothing keys whatever the
interlock says.

**Receive.** The unit streams audio over Ethernet using RTP. The Har example supplies
`audio-card = Draws857` for ALSA loopback capture with an empty `audio-source`.
That route requires access to the audio device. With a multicast `audio-source`,
the recorder joins RTP directly. Both routes provide mono S16_LE at 48 kHz.
The presence of the loopback service alone does not identify the recorder tap.

**Preflight and check.** No SCU-17, CAT port or PTT line is on this host, so the preflight checks
the group (no gale-ptt), the capture node, the unit's settings file (it sets `DRAWS_PI_HOST`),
draws-send, ssh and bash, and `draws-dry-run`. It opens and contacts nothing. `check` reports
`cat_port` as "none: radio NAME is a radio head", and lists the row under `radio_heads`.

**What the controller does in gale-key's place.** gale-key does these on the FT-897D; for a radio
head the controller does them, with gale-key's own rules:
- **No station ID is added to the burst.** The amateur table carries no `station_id` (Alex,
  2026-11-29: no CW ID), because the 2G ALE sounding identifies the station (MIL-STD-188-141B).
  The burst file the Pi plays is the file the burst builder made, unchanged, and the unit's path
  adds no audio to it and logs no `unit-id` line.
- **EMCON is checked again at the moment of the send**, just before draws-send: the core's
  `status` on its local API (gale-key's host file's `core-api`, default 127.0.0.1:4100), within
  0.5 s. EMCON on, or a core that does not answer, rejects the send as not keyed.
- **EMCON while a frame is on its way** stops it and cuts it ("EMCON on a radio head", below).
- **Each send's times** go on its `status.last` entry, as `unit_times`, for T3's order-to-air
  measurement (docs/test-procedure.md, section 4). Har's clock gives `order` (`unit_order` begins),
  `gate_end` (the DUMMY LOAD attestation read back), `send_start` and `send_end` (draws-send started and
  ended). The Pi's clock gives `ptt_on` and `ptt_off`, from the tx line draws-txwav prints. That
  line comes back on draws-send's own output, so no extra ssh is made. `audio_s` is the WAV's
  length as draws-txwav read it, and `ssh` says whether the send's orders rode the held-open
  connection (`held`) or each opened its own session (`plain`). Every time is a UTC time to the
  millisecond, or null where it was not read. A dry run records none from the Pi. On the held SSH path,
  `copy_end` is Har's time when the WAV upload SSH command succeeds, before the send command.
  The Pi reports `ptt_order` before it asks for PTT and `play_start` at playback. The interval from
  copy end to PTT order includes verification, remote preparation and LOAD, plus any clock offset.
**An operator's ALE call from the unit** (Alex, 2026-12-01: Har calls, Gangleri scans). A claim with `to` from
the operator (the core's claim on BOOK's y) is granted on the unit as on a gale-key radio; an automatic one is
refused. Its frames, the call, the acknowledgment and the TWAS, key through draws-send under `unit_call_gate`:
the held-open ssh connection, the table transmits, no send halted, and EMCON.
The operator's y is the claim's, so no `ale` grant is asked. The DUMMY LOAD attestation is not on the call's path
(Alex, 2026-12-01: *"if the DUMMY LOAD thing is causing problems drop it, it is a dev only hook and will not be a
production feature"*). The frames go by `draws-send --ale-answer`, the answer's path, because the acknowledgment
must start within the called station's Twr as an answer must. Each frame's end, the Pi's play start plus the
audio's length, is relayed to ale-link as `TXDONE N end=`, as gale-key's `played_end` is. Group calls, AllCall,
AnyCall and wildcards stay refused: `to` must be an individual address. The test
sounding from Har on 2026-11-29 was a burst file made with `tests/make_ale_wav.cpp --sound` and
sent with the unit's own draws-send, not through the controller.

The unit is tested on the dummy load only (Alex, 2026-11-28).

### EMCON on a radio head (mARScom-station#178)

This applies to each frame that the controller gives to `draws-send`: a message, an ALE call, an acknowledgment, an
answer, a TWAS and a 5066 frame. gale-key does this itself on its own stations. A dry run keys nothing and has none
of it. The release key cuts nothing. The engineering tools that key the unit are not part of it.

**When.** While a frame is on its way, the controller asks the core for EMCON (`{"cmd":"emcon"}`) at once and then
each second, from a thread of that frame. The core's `revoke` of all grants makes it ask at once. As gale-key does, it
cuts when EMCON is on, and also when the core does not answer within 0.5 s. After F11, a frame can still start in
the time until the next question (1 s at most). It is then cut.

**The links.** When this question reads "EMCON is on", the controller also ends the links, as the loop does. This
holds when F11 is pressed on and off again at once: the 5066 node does not send the cut frame again. A core that does
not answer ends no link, as with gale-key. The node can repeat the data when the core says again that EMCON is off.

**No start.** Each frame has a go file beside its WAV (`WAV.go`, `DRAWS_SEND_GO`). The Pi asks `go?` as its last act before PTT on. The go file is a FIFO, and `draws-send` reads it in
its timed go (`DRAWS_SEND_GO_WAIT=1`) only when the Pi asks. So the controller sees the question at that moment, asks
the core for EMCON, and writes `go` or `stop`. No frame that asks `go?` starts after F11.

- `go` only when the core says now that EMCON is off, the frame has no cut, its go file is not removed (EMCON, or the
  end of its link) and its watch runs. A core that does not answer means `stop`.
- A reader that already waits when the file is removed still gets `stop`.
- A prepared RLSU reply keeps its timed go, a plain file. EMCON is asked just before its `go` is written.
- F11 between `go` and PTT on ends in a cut.

**An answer, an acknowledgment and a channel reply** have a short reply window (mARScom-station#25). They ask `go?`
as each other frame does, and the core has 50 ms to say that EMCON is off: else `stop`. Their watch of the connection
is started only once `go` is written, and is not waited for. It begins about 0.1 s after `go` over a held connection,
and up to some seconds after it without one or over a slow network. In that time, or when the watch never starts,
nothing but F11 and the Pi's limit ends the frame.
**Is the connection held?** `status.unit_ssh` reads `"held": false`, with `why`, when no master ran at the check
after the last send. (`"ssh": "held"` in a send's `unit_times` says only that the setting is in use.)
`ANSWER_ASKS_GO` in `tools/gale_rx.py` is the one switch: off, they ask no `go?`, and one that is on its way to the Pi
at F11 can start and is then cut after a short time on the air.

**The cut.** One order to the Pi, over the same ssh as the tune. The controller sends the script, so nothing is
installed on the Pi.

1. PTT off (`draws-ptt off`). It waits for nothing.
2. Stop the frame's own send program and its player. The controller gives `draws-send` the WAV under a name with a
   token that is used once (`tx-TOKEN.wav`, a link beside the WAV). The send program is the process of the ssh user
   that has this name and `PI_TXWAV` in its arguments. Its player is its child, in the same ssh session. TERM, then
   KILL after 1 s. Nothing is stopped by program name alone. A `draws-ptt off` and the held player's service
   (`draws-txplay`) are never signalled. A send program that needed KILL leaves its watchdog (sleep, then PTT off),
   which could cut a later frame short. It is ended only after the proof: our processes gone and the pin low. Without
   the proof it stays, as a guard. The script says which watchdogs it noted before its first signal, and the
   controller gives them to its next script, which can no longer find them by the send program.
   **Known limit:** when no order gives the proof, the watchdog stays. It can then take PTT from a frame that starts
   within 2 minutes after a new start of gale-rx. The watch's own cut gives no watchdogs to the controller.
   A send program that is gone when the cut starts leaves its watchdog with no sure sign, and no order ends it.
3. PTT off again after each step, also when the step fails or hangs.
4. Wait at most 1 s for the transmit lock to be free. Then PTT off again, and read the pin.

The cut uses the `draws-ptt` beside `PI_TXWAV`, not `DRAWS_PTT` of `station.env`.

**Proof.** A frame is `cut` only when an order found its send program, its processes are gone, the transmit lock is
free and the pin reads low. Finding nothing shows nothing: the frame can have gone to its end, or not have started.
So F11 in a frame's last moment can read "not known" and stop the sends until gale-rx starts again; this is the safe
side. Without a proof, the controller orders the cut again, each second, for at most 130 s, and stops early when
`draws-send` has ended and nothing is left on the Pi. The Pi's own limit (`TX_MAX_SECONDS`, 120 s) has ended the
frame before that. When the first order has no answer after 1 s, a second one runs beside it over a connection of its
own. An order that was not heard to its end can still run on the Pi. With a proof from another order, or when nothing
was keyed, the controller waits until that script cannot run any more (14 s), and then gives the result. Without one,
the result is "not known". "run to its end" needs the program's PTT off before the earliest PTT off that any order can
have given, and an answer from each order. If a result of
`draws-send` is not known, the controller continues to ask for EMCON for those 130 s and can still cut the frame. A
`draws-send` that does not end 2 s after the last cut order is ended on this host.

**The watch of the connection.** One more script of the controller's own runs on the Pi beside each frame, over the
same ssh. Nothing is installed. The controller sends it a line each 0.5 s, from a thread of that frame, so a slow
main loop, core or log does not stop the lines.

- No line for 5 s is silence. The end of its input (gale-rx ended, ssh closed) is silence too. The watch then stops
  the frame with the cut above. In frames of 118 s with real packet loss, gaps of 1, 2 and 2.5 s never cut (2.5 s:
  27 of 27). From a gap of 3 s a cut is possible (3 s in one of three series, 3.5 s in two of three): after a loss
  TCP waits longer before each repeat, so the silence is longer than the gap. With the connection lost for good, PTT
  is off 4.6 to 4.8 s after the loss.
- It touches nothing while no process has the frame's token, so it never reaches the next frame. It ends after the
  line "end", after its cut, or when no line came for 135 s.
- A frame that asks `go?` gets its go only when the watch says that it runs (waited for at most 1 s at `go?`). A
  watch that does not start means: not keyed.
- An answer, an acknowledgment and a prepared RLSU reply do not wait for it. The log (`unit-watch`,
  `why_code=not-there`) says when it did not run.
- A frame that the watch cut reads "not known". So does a frame for which a watch that ran does not say what it did.
  After the line "end" the controller waits 7 s for that answer from a watch that was ready, so a gap at a frame's
  end does no harm. A frame does not wait for a watch that is not ready at its end.
- After a lost connection the controller sends no "end", and the watch cuts what is left of the frame.
- **A network gap of 3 s or more can cut a good frame without F11.** The screen says "not known", and no send goes
  to the unit until gale-rx starts again. When the watch ran and did not answer, the text says that the connection to
  the Pi was lost and that the watch stops the frame about 5 s after that; it does not say that it did.

**Start again after a halt.** The screen tells the operator to check that the radio does not transmit and then to turn
the station computer off and on: the service starts with the computer. No button and no command is on the screen. At
a terminal, `sudo systemctl restart gale-rx.service` does the same for gale-rx alone.
Each new start of gale-rx clears the stop, without the operator's check. This is also so after a crash (systemd
starts it again after 30 s, `Restart=on-failure`) and after a deploy.

**The next frame.** PTT off works on the pin, not on a frame. A frame has no result, and no next frame is ordered to
the unit, before its cut orders have stopped.

**What the operator reads.** The `why` of the send (`status.last`, the ALE outcomes, the node's frame) and the log
(`unit-send` with `why_code`, and `unit-cut` for each cut order):

| `why_code` | Meaning | Effect |
|---|---|---|
| `not-keyed` | The Pi or `draws-send` says that nothing was keyed, or nothing was ordered | As not keyed |
| `cut` | The proof above. Part or all of the frame can have gone out. The reason begins "cut on the air:", as the core puts "not keyed by the station controller:" before it | The send is rejected. Nothing stops later sends |
| `run-to-end` | The Pi's transmit line shows PTT off before the time of the first cut order | As sent |
| `not-known` | All other cases | As "may have gone out": no send to the unit until gale-rx is restarted |

An exit code of `draws-send` alone is not proof of "not keyed" either: a program that is ended by TERM after PTT off
can end with 2. Once "go" can have reached the Pi, exit 2 is "may have gone out". After a cut, by EMCON or by the
watch, exit 2 and 3 prove nothing. A result with a transmit line is never "not keyed". Exit 2 with no confirmed
copy is draws-send's own, from before any key, when no "go" can have been written.

**Not keyed, and no halt**, when no "go" can have reached the Pi: the frame's go file is a FIFO, there is no
transmit line, and either the controller wrote no "go" (the Pi asked, or the program ended by itself), or
`draws-send` ended by SIGPIPE at its write of the answer, as after a network gap at `go?`. The controller writes
"go" only within 1.2 s of `draws-send`'s read; later it writes "stop". The core has 0.5 s for the whole question
(50 ms for a short frame). A prepared RLSU reply's plain go file counts as written.
**Limit:** so exit 2 of such a reply stops the sends: a real one after a confirmed copy, and also one from settings
that `draws-send` finds missing before any copy.
The same holds after a cut that has the proof ("Proof", above): with no "go" written, no transmit line and no
"may have gone out" from `draws-txwav`, the frame is `not-keyed`, not `cut`, and nothing stops later sends.
That holds only when the Pi has asked `go?` for this frame, or for an earlier one since gale-rx started. A frame
that ends with exit 0 and was never asked takes that mark away and logs `pi-does-not-ask-go`.
**Limit:** a connection lost during the copy reads "may have gone out" and stops the sends.
**The Pi must ask `go?`** for this to hold: its `station.env` has no `DRAWS_TXWAV_GO=0` line, and its `draws-txwav`
is the current one. A Pi that keys without asking can fail after PTT on with no transmit line. Until the Pi has asked once since gale-rx started,
exit 2 after a confirmed copy, of a frame that was not asked, reads "may have gone out"; so does exit 3 after a cut
that has no proof. Exit 3 with no cut stays "nothing was keyed": the Pi's keying is off. Once a frame has run to exit 0 with no question (or left a transmit line, or `draws-txwav` said "may have
gone out"), every such end reads "may have gone out" and stops the sends. **Limit:** until then, on such a Pi, EACH
frame that fails with another code (the player fails) can read "nothing was keyed", not only the first one.

**A frame longer than 119.75 s** (the Pi's `TX_MAX_SECONDS` less the PTT lead and tail) is refused before its
order. On a radio head the 5066 node's longest transmission (`s5066-max-tx-ms`) is 100000 ms at most.
**Limit:** the 100000 ms is not measured: no WAV of the largest frame was made.

After a cut order, exit 0 of `draws-send` alone does not mean "sent". PTT off by itself does not stop the send
program, which then ends with exit 0.

**Limits.** The pin is the Pi's PTT output. It does not show what the radio does. The real unit has not been tested.
- After a proven cut no "end" goes to the watch: it stays on the Pi until its limit.
- When a long frame's watch was never ready, the result can wait 7 s for the answer to "end".

## What gale-key keeps (Physical)

gale-key becomes a small PTT gate under the controller [2]. It keeps:

- **The hardware PTT line**: RTS or DTR on the SCU-17's PTT port, both held low from boot.
- **The kill switch** on that line.
- **The root-held approvals**: `DUMMY_LOAD_CONFIRMED`, `PTT_CONFIRMED` and `ON_AIR_ENABLED`.
- **The bench and first-on-air steps**, with their own prepare, question and typed answer, now
  ordered by the controller from the kiosk's screen ("Local requests: the steps"). The root CLI
  steps are retired [2, "The steps on the screen"].
- **EMCON** (radio silence), read from the core.
- **The playback watchdog** follows the length of the audio plus a margin.
- **The station ID audio** is appended to each key when the service requires it.
- **The step times of every key**: the ms of each step from the order's connection to PTT on, in the key-up
  record (`t_ms`), and after PTT on in the key-down record (`t_post_ms`). They ride the record written anyway,
  with no write of their own [2, "The step times"]. The controller's mover is stopped while a frame is ordered
  or keyed (`docs/rx-scheduler.md` 7a, "The mover never lands on a key").

The operator's y stays in the kiosk and the core [1, D11]. gale-key keys a send on the
controller's order with no y token bound to the burst's bytes. An automatic send still passes its
standing-grant gate.

It takes orders only from the controller. It takes the peer's pid by `SO_PEERCRED` and accepts an
order only when `/proc/<pid>/cgroup` names the controller's systemd unit, `gale-rx.service`. No new
account is needed: this guards against mistakes, as gale-key's threat model does [2]. As the last
gate, it checks each order again against the same table, through the same loader. It holds no
band or service rules of its own, and no transmit world: the order names the service. PTT is the
hardware line only (station design v1.9). CAT PTT retires, and gale-key never writes CAT and never
tunes. A host file with `cat-ptt` set to on is refused at start.

**The channel comes from the controller (Physical).** gale-key holds no channel table and reads
no channel plan. The core keeps channel labels only, so a channel added by label has no dial
there. gale-key takes the channel's label, service, dial and mode from the controller's `radio`
report, which gale-rx fills from its own channel table (the label and service of the row it
tuned) and a fresh CAT read (the dial and mode). On every prepare and key it asks `radio` and
refuses unless the reported channel and service are the order's, and the claim too when the
order names one. A label the controller reports in another service is refused with both service
names; no answer is refused as "the channel can't be checked". It then runs its gates on the
reported dial and mode: inside HF, mode DIG, the service's `default_mode`, and the passband
inside the service's `bands_hz` and `data_segments_hz`, and for automatic control its
`auto_segments_hz`. Just before PTT on it asks `radio` once more and keys only when the dial,
mode, channel, service and claim are the ones it checked. A step that keys (bench, first
on-air) therefore runs under a claim the controller takes, and the controller tunes the radio
before gale-key's prepare, so the step's answer is bound to the dial the radio is on; the claim is
released whatever the result ("Local requests: the steps").
The host file's `channel-plan` key is retired: accepted, listed in status, never read.

**Deploying the controller and gale-key.** gale-rx runs from the checkout, but on Gangleri
gale-key runs an installed copy in `/usr/local/lib/greybeard-ale`, with its own `services.py`
beside it (#34). `scripts/deploy_station.sh --host STATION` is the one deploy for both, and for every other file
the station's services run or load. Each station's map lives in `deploy/stations/`. The script
records each file's sha256 in `/var/lib/greybeard-ale/deploy-manifest.json`, and its `--verify`
names every running file that differs from that record or from the checkout
(`docs/deploy-station.md`).

## Known consequences

- **Two stations, one first word.** Each station's amateur address is its call with a station digit (stage 3,
  item 12), so Gangleri's and Har's addresses share their first ALE word. A scanning call carries only that word
  (141B A.5.5.3.1), so Gangleri's scanner cues on any call to either station. The controller ignores a cue while
  its transceiver is claimed or an ALE frame of its own is under way, which covers its own calls. A call between
  other stations that share the first word moves the FT-897D for up to Twce, and ale-link answers nothing there.
- **The WWV clock block.** While the scanner is in its WWV block (25 min every 240 min in the amateur plans)
  it hears no ALE outside the WWV window, so a call then is not cued.

- gale-term's `k` keys through gale-key directly, so it stops working at stage 1, item 4. This
  is accepted, because gale-term is not installed on Gangleri. Stage 4 removes `k` or puts it
  through the controller.
- This document supersedes the gale-key interface in `docs/gale-tx.md`. That section is
  rewritten at stage 1, item 4.
- The installer ships `tools/services.py`, the service tables and the radio table beside
  gale-rx (stage 1, item 7), and with D16 `tools/radio_drivers.py` beside gale-rx and the radios'
  data files, `plans/radios/`, in `/etc/greybeard-ale/radios/` with the table. With D11 it also ships gale-tx and `m110a_tx_file` beside gale-rx,
  and it points gale-key's `outbox` at `/var/lib/gale-rx/outbox`.
- `scripts/install_core.sh` starts a core that has the link with `--link controller`,
  `--controller-sis-dir /run/gale-rx` and `--controller-socket /run/gale-rx/control.sock`, with
  no `--tx-cmd` and no gale-key socket (stage 1, item 7). The core's unit is the system unit
  `appliance-core.service`, and the core runs in that unit's own control group. A
  `gale-key-socket` or `controller-socket` line in the core's `appliance.conf` stops the install
  and the launcher. `scripts/install_gale_term.sh --core` takes the same route from the same
  function, so the two installers cannot disagree.
- **`core-unit`.** When the controller's `gale-rx.conf` names no `core-unit`, the core's
  installer adds `core-unit = appliance-core.service`. It adds the line only once the new core
  is active, and a switch that rolls back takes the line out again. `--remove`, which takes the
  unit away, takes the line out too. So the controller is never left naming a unit that is not
  there: with no system unit of that name it would look for a user unit of it, which any
  process of the station user can start. A file that names another `core-unit` stops the
  install, and one that sets `core-cgroup` is left as it is.
- **The lock on `gale-rx.conf`.** Two installers change that file: the core's adds `core-unit`,
  and `scripts/install_rx_sched.sh` writes `scu17-serial`. Each replaces the file by read, copy
  and rename, so each takes one lock first: `flock` on the directory that holds the file, held
  from before the read until after the rename. The wait is `GALE_CTL_LOCK_WAIT_S` (10 s). A lock
  not had in time writes nothing: `install_rx_sched.sh` stops before it installs anything, and
  `install_core.sh`'s switch rolls back.
- **`SEND PATH NOT LIVE`.** A core install that says "done" has not shown that the station can
  send. The controller reads `core-unit` only when it starts, and the core's installer restarts
  the core and nothing else. When the run added `core-unit`, or the host has no controller, its
  last line is `SEND PATH NOT LIVE until gale-rx is restarted`, with the reason. Until then a
  controller that runs refuses the core on every SIS socket, and its `status.sis.why` gives the
  reason; with no controller nothing answers the link.
- **`--no-controller`.** A host that is to have no station controller, such as a practice or
  test stand, is installed with `--no-controller` (both core installers take it). A core that
  has the link is then not given it. It keeps the burst path, with `--tx-cmd` as before the
  link, and the controller's settings are not read or changed. Nothing such a core sends
  reaches a controller or gale-key.
- **The restart order.** `scripts/install_rx_root_gangleri.sh` writes the tables (its step 9)
  and restarts the programs that read them (its step 10): gale-rx, then gale-key, then the
  core, each only when it is running, one at a time by `systemctl try-restart`. gale-key asks
  systemd for the controller's control group when it starts, so gale-rx must be active,
  within 30 s, before gale-key's restart is asked. After a failure the units not yet reached
  are left running. At the end each unit is checked again and gale-key is asked for its status.
  The run exits non-zero and names the unit when a restart fails, a unit is not active, or
  gale-key says `controller_cgroup: unresolved` while gale-rx runs. A running gale-key whose
  `--status` has no `controller_cgroup` (one installed before it) is refused before any restart,
  exit 2, naming the fix: install gale-key first, then run it again. Nothing is ever started.
- **The restart-pending stamp.** A table that was written is not in force until that restart
  has succeeded, because each reader loads the tables at its start only. Step 9 leaves a stamp,
  `/var/lib/greybeard-ale/tables-restart-pending`, before its first write, and only a step 10
  that succeeded removes it. While the stamp is there every run does the restart, though it
  finds each table current. `--no-restart` skips the restart and says `RESTART PENDING`.
- **D11, what retires:** every request the core made on the local socket (`prepare` for a send,
  `key`, `claim`), the WAV hand-over through the core's outbox, the `refused` result
  file and journal the controller kept for the core, the core's own gale-tx run, and gale-key's y
  token on a core send.
- **D11, what stays local:** from the core, `status` (read only), and `prepare` kind
  `standing:MODE`, `grant` and `revoke`. Stage 2 adds the scanner's requests (`scan_*`,
  `services_on`). Stage 3 adds the steps (`steps`, `step_prepare`, `step`, `step_cancel`). Not from
  the core: `claim`, `release` and `tune` (bench steps and station tools) and `radio` (gale-key
  alone). Stage 3 adds the channel table's view and reload (`channels`, `channels_reload`).
- `docs/services.md` is unchanged by D11. The service is the socket, and a socket is opened for
  each table with `transmit` true.
- **Stage 1's done-when** has Alex see, on the y question, the channel the controller chose and
  its service, in place of picking an HFN channel [1, D11].

- **Stage 2, the scanner under the controller.** The core stops reaching the scanner's socket:
  its `--link-socket` becomes the controller's control socket, and its scanner calls become the
  `scan_*` requests. Until the core does, the scanner's socket takes the core as before (no
  `GALE_CONTROL_PEER_UNIT`). `scripts/lib_world.sh`, `local/world`, `ale-world.path`, the
  `GALE_WORLD` and `GALE_AMATEUR_*` settings, the world resolver of `tools/gale_msg.py` and
  `local/merged/` retire: the tables and the operator's list decide.

## References

[1] A. Pennington, "MSC roadmap v2.3," greybeard-ale issue 18, GitHub, with its comment on
decision D11. [Online]. Available:
https://github.com/Alex-Pennington/greybeard-ale/issues/18

[2] A. Pennington, `docs/gale-tx.md`, greybeard-ale, GPL-3.0: "PTT", "Guards", "The operator's
y", "Threat model", "Files", "The core's outbox" and "The service's interface".
https://github.com/Alex-Pennington/greybeard-ale

[3] A. Pennington, `docs/services.md`, greybeard-ale, GPL-3.0.

[4] *Interoperability and Performance Standards for Medium and High Frequency Radio Systems*,
MIL-STD-188-141B, Appendix D, "HF Radio Networking," and Appendix H, the HF MIB, U.S. Department
of Defense, 1999.

[5] The SIS as built here: `src/s5066_sis.h` and `docs/s5066-node.md`, "What the SIS does" and
"SIS field table", greybeard-ale, GPL-3.0. Their sources: Wireshark, `packet-s5066sis.c`,
GPL-2.0-or-later, https://gitlab.com/wireshark/wireshark, and the NATO C3 Agency's `sis5066.h`
as carried in Rhizomatica's open5066, BSD-style licence (`COPYING_sis5066_h`),
https://github.com/Rhizomatica/open5066. Both are kept under `sources/external/`. STANAG 5066
itself is not held here.

[6] A. Pennington, `src/appliance-core/docs/stanag-5066-client.md`, phoenix_nest_mars, the core's
5066 client: "How it works", "Pieces", "The wire form".
https://github.com/Alex-Pennington/phoenix_nest_mars

[7] Koski, Nieto and Stringer, "STANAG 5066 for Wideband HF," Harris Corporation. It gives
the SIS Maximum Transmission Unit, 2048 bytes (Edition 3), and says what a
5066 node is for: ARQ, with data-rate adaptation, over the modem. Supplied by Alex; no copy is
kept in this repo, and its publication details are not recorded here.

[8] *STANAG 5066: Profile for HF Data Communication*, Annex A, "Subnetwork Interface Sublayer,"
version 1.2, NATO. Held in `msc-handoff/standards/stanag-5066/` on Saga.

[9] *STANAG 5066: Profile for HF Data Communication*, Annex F, "Subnetwork Client Definitions"
(information only), version 1.2, NATO, Table F-1, "SAP ID Assignments". Held in
`msc-handoff/standards/stanag-5066/` on Saga.

[10] Yaesu Musen, *FT-897D Operating Manual*, EH012M105, "CAT Data Protocol" and "Opcode Command
Chart," printed pp. 64-65.

[11] A. Pennington, PC-ALE-PAL, `include/pal/radios/icom_civ.h` and `kenwood.h`, MIT licence,
https://github.com/Alex-Pennington/PC-ALE-PAL. Read for framing only; nothing of it is imported or
copied.
