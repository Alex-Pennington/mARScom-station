# Services: one table per service

The station works one or more services, such as amateur, MARS, and later SHARES or CFARS. A
service is a name plus a table. The table is data and holds every rule that differs between
services. No program carries a service's name or rule in code, and no program accepts only two
fixed names. A value that names no table is refused, never treated as MARS. This is the design of
record in roadmap greybeard-ale #18 [1], sections 1 and 2.

**Layer.** The service tables and their loader are **Network management**, the station's data
fill [5, D.4.4]. They sit beside the layers of MIL-STD-187-721D (Application, Transport, Network,
Data link, Physical), and every layer reads them [1, section 2, "The layers"]. Each service is one
network. Each column group below names the layer that applies it, and a layer reads only the
columns of its own layer.

## The table format

- One file per service, `<service>.json`, one JSON object. JSON because every reader can parse it
  with no new dependency: the Python tools, the core's C++ and the kiosk.
- `service` is the name, and it equals the file's stem. A name is 1 to 16 of `a-z`, `0-9` and `-`,
  and starts with a letter. `both` is never a service name.
- `version` is `1`. A file with another version, a missing column, an unknown key or a value of
  the wrong type is refused whole. There are no defaults: every column is written out.
- Frequencies are whole Hz. A range is `[low, high]`, inclusive, within HF.
- `null` means "this service sets no such rule", where the column below says so. An empty list
  means "none allowed".

## The columns

### Identity (read by every layer)

| column | meaning |
|---|---|
| `service` | the name |
| `display_name` | what the kiosk shows |
| `worked` | the station works this service: its channels are scanned, its traffic is held, and it is listed. The operator's on/off at the kiosk (stage 2) can turn off a service marked `true`. It can never turn on a service marked `false`. |
| `transmit` | the service may transmit from this station. With `false`, the service only receives. |

### Radio (`radio`): Physical

The transceiver's side of a send: where the dial may be, and in what mode. Choosing which channel
to use is Data link and belongs to the link controller [5, D.4.2.8.2].

All digital traffic is upper sideband (USB), so the table has no sideband column. The radio's
DIG/U menu is the operator's panel setting. The controller sets DIG mode by CAT as part of each
channel's setup (Alex, 2026-11-26, #18).

| column | meaning |
|---|---|
| `bands_hz` | ranges that every key's whole passband must lie inside one of; `null`: the link controller's channel table is the only limit |
| `data_segments_hz` | ranges that a data key's whole passband must lie inside one of; `null`: no segment rule |
| `auto_segments_hz` | ranges that an automatically controlled key's whole passband must lie inside one of; `null`: automatic control is not limited by segment; `[]`: never automatic |
| `default_mode` | the radio mode a channel of this service keys in (`DIG`, the DATA jack) |
| `passband_hz` | the width of the passband above the dial (USB) |
| `waveforms` | the service's waveform capabilities, including ALE link control |
| `radio.voice_modes` | optional ordered list of codec and waveform profiles for voice |
| `payload_modes` | optional ordered list of serial-tone data mode names offered in Compose |

### Keying (`keying`): Data link and Physical

The station ID and the identity are Data link (channel access).

| column | meaning |
|---|---|
| `station_id` | `null` when the service needs no station ID. The amateur table carries none (Alex, 2026-11-29: the 2G ALE sounding identifies the station, MIL-STD-188-141B). Otherwise: `interval_s`, the longest gap allowed between IDs; `margin_s`, so that the ID goes out at the end of a key when this key plus the longest key that could follow would end later than `interval_s - margin_s` after the last ID; `form` (`cw`), `wpm`, `tone_hz`, `level_dbfs`, `gap_s` (the silence between burst and ID); and `counts`, the kinds of key whose ID counts toward the interval |
| `identity_file` | the station's call file for this service, relative to the station's `local/` directory; `null` when the service keys without a call |
| `call_pattern` | the regular expression for station addresses. The amateur service follows MIL-STD-188-141B Appendix A, A.5.2.4.4. The pattern does not separate nets from stations: a net address has an address structure identical to an individual station address (A.5.2.4.5), and a station holds its net addresses apart from its self addresses (A.4.3.2). Nets are configured separately (the book's collectives) |
| `listen_only_without_call` | `true`: with no valid call in `identity_file`, the service receives and never keys |
| `step0_bench` | optional boolean. The station sets `keying.step0_bench: true` on exactly one transmitting service to enable keyed Step 0. Zero or multiple opt-ins refuse the run. The chosen channel must still pass the existing keying checks. |

### Priority (`priority`): Data link

Channel access: the claim on the one radio.

Each number is the service's claim on a radio, and a larger number goes first. Claims are per
radio (`docs/station-controller.md`, "Priority").

| column | meaning |
|---|---|
| `radio` | the service's receive schedule |
| `operator` | a send the operator confirmed with y |
| `automatic` | a send made under a standing grant |

How the controller applies these numbers is in `docs/station-controller.md`, "Priority".

### Messages (`messages`): Application, Transport, Network and Data link

`encryption` and `reference_old_s` are Application, and `names_private` is Network. `automatic_modes` names modes in three layers:
routing is Network, auto-QSL (a receipt) is Transport [5, D.5.2.5], and machine answers are
Application. `key_source` (the linking-protection key) and `acks` (frame ACKs) are Data link.

| column | meaning |
|---|---|
| `encryption` | `true` when traffic may be enciphered |
| `key_source` | where the service's link key comes from; `null`: none |
| `acks` | `none`, or the acknowledgement behaviour the core applies (stage 5) |
| `automatic_modes` | the automatic modes allowed (`routing`, `machine`, `auto_qsl`, `ale`); `[]`: none. `ale` is the answer to a 2G ALE call (Data link, 141B Appendix A, A.5.5.3.3): no operator acts, so each answer is a key under automatic control |
| `reference_old_s` | seconds after which compose marks a reference item old (Application); a whole number above 0 |
| `names_private` | `true`: this service's station names never go out in a send of another service (Network: compose checks the text of every other service's send against this service's address list) |
| `module` | optional. The message rules of the service (mARScom-apps). `null`: the ACP forms as written. `mars`: the MARS rules. `ars`: the amateur rules. 1 to 32 of a-z, 0-9 and `-`, or `null`; any other value refuses the table. A name that the core does not have loads, and the core composes nothing for that service. A table without the column takes the rules that every service had before the column, the MARS rules. `scripts/install.sh` adds the column to an installed table that is byte for byte a published version without it, also when the station values hold that version (`plans/services-before-module.txt`) (Application) |
| `originator_prefix` | optional. The words before the station's call in the originator's designation: ACP 127(G) Annex B format line 6 ("Prosign FM; originator's designation") and para 133 ("Originator's sign"). Capital words of A-Z, 0-9 and `-`, one space between them, at most 32 characters, no `/`. Any other value, `null` or an empty string refuses the table. A table without it gives the call alone (Application) |
| `channel_designator` | optional. The three letters after VZCZC, the "Station and Channel Designator" of ACP 127(G) para 112.a, which para 202.c.(1) puts after ZCZC in the transmission identification. Exactly three capital letters A-Z. Any other value refuses the table. A table without it assigns none (Application) |

Where a table assigns no `channel_designator`, an ACP 127 message goes out with a bare VZCZC, as a 16L message does. That is a departure from ACP 127(G) para 202.a, which gives the channel number in every transmission identification (Alex, 2026-11-29, ROADMAP c831c0f). The amateur table carries neither column.

A table has no `formats` column. A service locks mode and cipher, and message format is not a
service check. The core takes a service's formats from each format against the service's cipher
lock: every format may go in every service, except a format enciphered by definition, which is
refused where `messages.encryption` is false. The core cites ACP 127(G) paras. 146.a, 144.a and
222.a, ACP 126(C) paras. 106-107 and ACP 201(A) para. 313 for this (its `docs/api.md`, Services,
"Format eligibility"). The core ignores `messages.formats`: `tools/services.py` accepts the key
and ignores it, and a table without it loads.

### Receive (`receive`): Data link

Channel selection and the receive schedule. The station controller reads these columns and
gives each radio its work: the scanner (the RSP2's driver) its scan set, and the FT-897D its
schedule and park (`docs/station-controller.md`, "The scanner"). A service's receive columns
apply only while it is worked and on.

| column | meaning |
|---|---|
| `scan_plan` | the service's scan set (HF MIB `hfChannelSetTable`): a scanner plan whose channels are all this service's, relative to the station directory; or a net schedule (`.txt`), whose net slots scan this service alone and whose free slots join the other services' plans. At most one worked service has a schedule. Every channel in it must be a row of the channel table of record |
| `schedule_source` | where the service's receive schedule for the FT-897D comes from; `null`: no schedule |
| `park_channel` | the channel label the FT-897D rests on for this service between slots, a row of the channel table; `null`: none |
| `overflow_engine` | `true`: this service's windows may go to the overflow engine and the spool. `false`: they are decoded on the station only, and never spooled |
| `trim` | `null`: no trim. `auto_only`: the operator may trim this service's scan to the channels its scan plan marks `auto`; the other services' channels are not touched |

### Data (`data`): Network management

Each service's data stays in its own folders. `<terminal>` stands for the station's store root, and
a relative path is under the station's `local/`. The scanner's launcher reads these columns
through the loader and gives each worked service its own outputs.

| column | meaning |
|---|---|
| `word_log` | the folder of the service's day word logs (`words-YYYYMMDD.jsonl`). A word goes to its channel's service only |
| `captures` | where the engines write the captures and verdicts of this service's channels |
| `spool` | where this service's visits wait for an engine (with `overflow_engine` true) |
| `store` | the service's folder in the store; its LQA database is `store/lqa/lqa.sqlite` |
| `fallback` | the local folder each output above falls back to while the store is not mounted or stops taking writes (`fallback/words`, `fallback/captures`, `fallback/spool`); the catch-up moves it into the store |

## The amateur table, as it ships

The amateur table is public. Its master is `plans/services/amateur.json`, and this document
carries no copy of it. Its values are the rules that `tools/gale_key.py` codes today [2], moved
out of code, and `tests/test_services.py` checks them against those constants by import. The
source of each value follows.


`radio.payload_modes` is a JSON string array. Mode names use the modem's
spelling, such as `75S`, `75L` and `600S`. The number is the data rate and
`S` or `L` identifies the short or long mode. The supported data names follow
the serial-tone preamble in MIL-STD-188-110A (30 September 1991) and
MIL-STD-188-110B (27 April 2000), both §5.3.2.3.7.2.1 and Table XV.
MIL-STD-188-110D with Change 1 (6 November 2024), Appendix A §A.5.1.1.8
reports the receive data rate and blocking factor used to recover the mode.
[110A Table XV](https://www.sigidwiki.com/images/b/bd/MIL-STD-188-110A.PDF#page=49)
· [110B Table XV](https://tsc-60.cellmail.com/tsc-60/HF80/188-110B.pdf)
· [110D Appendix A](https://quicksearch.dla.mil/Transient/8BCC75E083A9448B969A192F8B24C03F.pdf#page=51)

Omitting the column or giving an empty array leaves Compose without a picker
and preserves controller-default sends. When the list is present, Compose
selects the first entry and offers the entries in table order. The controller
requires local metadata for each SIS submission in that service. It consumes
the metadata once on the bound connection and checks it against the U_PDU
digest. The selected mode applies to that message only. ALE stays in
`radio.waveforms`.

Where each value comes from:

- **`bands_hz`**: the US amateur HF bands, 47 CFR 97.301, with 60 m left out because it is
  channelized and never keyed here (`AMATEUR_BANDS_HZ`, `tools/gale_key.py:301-307`).
- **`data_segments_hz`**: the 47 CFR 97.305(c) RTTY and data segments, US only. License-class
  sub-bands are not checked (`DATA_SEGMENTS_HZ`, `:308-315`).
- **`auto_segments_hz`**: the 47 CFR 97.221(b) automatic-control segments (`AUTO_SEGMENTS_HZ`,
  `:224-231`). `tools/qrg_plan.py --hflink` reads it from the table (`--service-table`) to mark
  a plan's `auto` channels.
- **`passband_hz`**: `AUDIO_HZ` (`:232`), above the dial: all digital traffic is USB, and the
  HFN plan's dials are USB dials (`:1733-1736`, `:1751`).
- **`default_mode`**: `DIG`, the DATA jack (`:1751`). The controller sets it by CAT as part of
  each channel's setup.
- **`station_id`**: the amateur table sets it to `null`: no station ID, on Alex's ruling of
  2026-11-29. The 2G ALE sounding identifies the station (MIL-STD-188-141B calls soundings
  "station-identifiable transmissions"), and no standard defines a CW ID. What follows is the rule
  gale-key codes for a table that does set one: the 10-minute ID of 47 CFR 97.119(a). `ID_DUE_S = 570` is 600 s less a 30 s
  margin; the rest are `ID_WPM`, `ID_TONE_HZ`, `ID_DBFS`, `ID_GAP_S` and `ID_KINDS`
  (`:235-242`). The due rule is `id_due` (`:2364-2372`), which also sends the ID on every final
  key and on the first key with no ID yet.
- **`call_pattern`** follows the individual address grammar in
  [MIL-STD-188-141B Appendix A, A.5.2.4.4.1–2](https://hflink.com/standards/ALE_standard_188_141B.pdf#page=91).
  A basic address has 1–3 characters and an extended address has 4–15. Both use A–Z and 0–9.
  The identity file omits the stuffing described in A.5.2.4.3. Alex, 2026-12-18:
  *"This mistake conform to the standards."* The pattern is `^[A-Z0-9]{1,15}$`.
  The pattern does not separate nets from stations. MIL-STD-188-141B A.5.2.4.5 gives a net
  address an address structure identical to the individual station address, and A.4.3.2 has a
  station hold its self addresses and, separately, the net address for each net-member self
  address. The station knows its nets from configuration (the book's collectives), not from format.
  **Superseded** on 2026-12-18: Alex's ruling allowing one trailing station digit on
  2026-11-30 (ROADMAP, 2026-11-30 00:36Z): *"append a 1 and a 2 to th ecallsign and address"*.
- **`identity_file`**: `listen_only_without_call` comes from guard 5 of [3] and from
  `tools/gale_key.py:2122-2125`.
- **`encryption`, `key_source`**: 47 CFR 97.113(a)(4) forbids messages encoded to obscure their
  meaning. The public default key means "no linking protection, no encryption" [4].
- **`reference_old_s`**: 259200, the kiosk's 72 h mark on an old reference item
  (`apps/gale-web/src/screens/compose/amateur.ts:16`), moved out of code.
- **`names_private`**: `false`. Amateur station names are public. The kiosk's check for MARS
  names in an amateur send (`apps/gale-web/src/confirm/mars-names.ts`) becomes MARS's `true`.
- **`automatic_modes`**: `ale`, `routing`, `machine` and `auto_qsl`. `ale` is Alex's ruling of
  2026-11-30: the station answers an ALE call addressed to it by itself, as 141B Appendix A
  requires. Stage 5 sets `routing`, `machine` and `auto_qsl`. The operator grants each mode with a
  y, and each send under it is a key under automatic control. gale-key refuses a grant for a mode
  the table does not list (`standing_check`, `tools/gale_key.py`), refuses a grant without the
  operator's y token, and refuses an automatic key with no grant for its service and mode. It keys
  only inside `auto_segments_hz` (47 CFR 97.221; `services.key_refusal`, `tools/services.py`),
  under EMCON and the radio read back. gale-rx refuses an automatic send whose mode the
  table does not list or the operator has not granted.
- **`acks`**: `none`: the table sets no ACK policy of its own. The core sends its ACKs and
  answers only as `machine` automatic sends, so an amateur ACK goes on air only once the operator
  has granted `machine`, under the same gates.
- **`receive`, `data`**: the HFN plan, the amateur store folders, the trim and "never the
  overflow engine" [4].
- **`voice_modes`** is an optional list of distinct Stage 7 profile IDs.
  `codec2-700c` uses Codec2 700C over 1200S data. The profiles
  `melpe-600`, `melpe-1200` and `melpe-2400` use the corresponding
  110D short-interleave digital voice modes. Omission or an empty list
  authorizes no voice profile. An operator can select only profiles
  allowed by the service and supported by the station's installed codec
  and modem.

- **`waveforms`**: `110a`, what gale-tx builds today [3], and `ale`, 2G ALE (MIL-STD-188-141B
  Appendix A, FED-STD-1045), added on Alex's ruling of 2026-11-29 so that Har can make an ALE call.
  `ale` is the name the code already gives 2G ALE: gale-rx's decode results (`tools/gale_rx.py`,
  `res["ale"]`) and the proofs' "2G ALE" stage (`tools/proofs_report.py`). The controller does
  not yet originate an ALE call: making ALE links is stage 4 (the roadmap, stage 4, "2G ALE makes and
  releases the link"). Stage 4 sets the list compose offers. `aqc-ale` beside `ale` opts the service in
  to AQC-ALE (MIL-STD-188-141B Appendix A, A.4.5), which the station works in addition to basic 2G
  (`docs/ale-aqc.md`, "Service tables").
- **`priority`**: operator sends above automatic sends, and both above the receive schedule.

## The MARS table: structure only

The MARS table has every column above, and `service` is `mars`. Its values are restricted. They
are written on the station by the station build and never enter a repo, an issue or a log.
Nothing here or in code supplies a MARS value. A station with no MARS table works no MARS.

```json
{"version": 1, "service": "mars", "display_name": "<station>", "worked": "<station>",
 "transmit": "<station>",
 "radio": {"bands_hz": "<station>", "data_segments_hz": "<station>",
           "auto_segments_hz": "<station>", "default_mode": "<station>",
           "passband_hz": "<station>", "waveforms": "<station>"},
 "keying": {"station_id": "<station>", "identity_file": "<station>", "call_pattern": "<station>",
            "listen_only_without_call": "<station>"},
 "priority": {"radio": "<station>", "operator": "<station>", "automatic": "<station>"},
 "messages": {"encryption": "<station>", "key_source": "<station>",
              "acks": "<station>", "automatic_modes": "<station>", "reference_old_s": "<station>",
              "names_private": "<station>", "originator_prefix": "<station, optional>",
              "channel_designator": "<station, optional>"},
 "receive": {"scan_plan": "<station>", "schedule_source": "<station>", "park_channel": "<station>",
             "overflow_engine": "<station>", "trim": "<station>"},
 "data": {"word_log": "<station>", "captures": "<station>", "spool": "<station>",
          "store": "<station>", "fallback": "<station>"}}
```

A later SHARES or CFARS table follows the same pattern.

## Where the tables live, and who may change them

- On the station: `/etc/greybeard-ale/services/<service>.json`. The directory and every file in
  it are owned by root, and no one else can write to them.
- The installer, running as root, writes them. It copies a public table such as amateur from the
  repo. It copies a restricted table from the station build's own source. It then restarts every
  program that reads the tables.
- **Shipped and locked.** The kiosk shows the tables, through the core's `services_list`. It
  never edits them, and no API call writes them. A change is a new table, written by the installer.

- **Tables on a dev host (Application and Station layers; Alex, 2026-11-29, Har).** A dev host runs
  the core with `--services-unlocked`, which takes tables owned by the running user. The Python
  programs that read the tables (gale-rx, lqa-db, scan-set, channels) must agree, or the host needs
  a copy in `/etc` that goes stale. They read `GREYBEARD_SERVICES_UNLOCKED=1` from their own
  environment (a unit's `Environment=`): the trusted owner is then the uid the program runs as
  (`tools/services.py` `trusted_uid()`). The rest of the rule stands: the directory and every file
  owned by that uid and writable by no one else. A program running as root trusts root's tables
  whether or not the variable is set, so gale-key's keying files are no looser for it. A station
  never sets it.

## The loader (Network management)

There is one loader, `tools/services.py` in greybeard-ale (stage 1, item 2). Every greybeard-ale
program reads the tables through it and nothing else: the controller, gale-key, the scanner's
launchers and the resolvers it replaces. It works under this contract:

1. **It reads the directory at start.** A program that reads the tables takes a change only when
   it is restarted.
2. **It refuses a file whole** when the file is not root's, is writable by anyone else, is not a
   regular file, or fails the format above. The loader says why, and that service is not loaded.
   The other services still load.
3. **An unknown service is refused.** Asking for a service that has no loaded table is an error
   that names the service, "no table for service `<name>`". It is never read as MARS, never read
   as any default, and never read as "both".
4. **Valid means "has a table".** No list of names exists anywhere else.
5. **`world` is an alias for `service` for one release.** A request or file that carries `world`
   and no `service` is read as `service`, with one log line per caller. Carrying both with
   different values is refused. After that release, `world` is refused.
6. **Restricted values stay private.** The loader never logs a range or a frequency. Its command
   line, `gale-services list` and `gale-services check`, prints names, the columns without
   frequencies, and each refusal.
7. **The core reads the same files itself**, under this contract, with no IPC to the loader. It
   is tested against the fixture tables that the loader's own tests ship.

## The columns against FM 6-02.74 and FTR 1047/3 (Network management)

Roadmap #18, section 3.4 and stage 2: the field manual calls a service's table a network's
communications plan [6, chapter III and Appendix E]. Its ALE and channel parameters are in
chapter III, and its example plan is Appendix E (channel matrix, address matrix, ALE parameters)
and Appendix F (the same plan as a radio programming application writes it). Each column below
is set against the manual's name for it.

- **same**: the manual's name and meaning.
- **renamed**: the manual's meaning, under our name.
- **departure**: no name in the manual, or a different meaning, with the reason.

No column is renamed in code. The renames proposed are in the last list below.

| Our column | FM 6-02.74 name | Verdict |
|---|---|---|
| `service` | the net, or network, and its plan (ch. V, "NET 1. Define"; App. F, "Plan Name", "Net JTF NET") | renamed: "service" is #18's word (statement 3), and one service is one network [1, section 2] |
| `display_name` | "Description" of the plan (App. F) | renamed |
| `worked` | none | departure: whether this station works the network is a station setting, not part of the plan the network issues |
| `transmit` | "RX Only" (ch. III 2; App. E; App. F channel report) | departure: the manual sets RX Only per channel. Ours is set per service, with the sense inverted, because a service is received or transmitted whole |
| `radio.bands_hz`, `data_segments_hz`, `auto_segments_hz` | none | departure: the manual's plan assigns each channel a frequency and says nothing of band rules. These columns hold a licence's rules (amateur: 47 CFR 97.301, 97.305(c), 97.221(b)) |
| `radio.default_mode` | "Modulation type (AKA emission mode)" (ch. III 2; App. E "Mode"; App. F "Modulation") | renamed. The manual sets it per channel. Ours is the service's radio mode (`DIG`), and the channel table holds each channel's `mode` (USB) |
| `radio.passband_hz` | "Channel bandwidth" (ch. III 2; App. E "Bandwidth" 3.0; App. F "3000 Hz") | renamed: one width for every channel of the service |
| `radio.waveforms` | "Modem Type" and the modem presets (App. F) | departure: the manual leaves data out ("this document does not cover the use of data in an ALE network", ch. III) |
| `keying.station_id` | none | departure: a station ID, which the amateur table does not use (`null`, Alex, 2026-11-29: the 2G ALE sounding identifies the station, 141B). The manual's "Sound enable/disable" and "Sounding interval" are ALE soundings, not an ID |
| `keying.identity_file` | "Address", the self address (ch. III 1(1); App. F "ALE Self Addresses", "Call Sign") | renamed: ours names the file that holds the self addresses, not the addresses |
| `keying.call_pattern` | the address format, "three to fifteen alphanumeric characters" (ch. III 1(1)) | departure: the manual gives one format for all networks. The amateur service follows MIL-STD-188-141B A.5.2.4.4.1–2 (1–15 alphanumeric characters), per Alex, 2026-12-18, *"This mistake conform to the standards."* |
| `keying.listen_only_without_call` | none ("RX Only" is per channel) | departure: a licence's rule, no key without a call |
| `priority.*` | "Type/priority of traffic", in the network SOP (ch. V 1.c(3)) | departure: the manual leaves priority to the SOP. Ours is each service's claim on a radio (MIL-STD-188-141B D.5.2.5.1; STANAG 5066 rank) |
| `messages.encryption` | "Communications Security" (ch. III 3; App. E "Comsec"; App. F "Crypto"; ch. V "Encryption standard") | renamed: ours says whether traffic may be enciphered, not which device or key |
| `messages.key_source` | "Linking protection", its "LP key material" (ch. III 6) | renamed |
| `messages.acks` | "ARQ Mode: ACK" (App. F, message transfer configuration) | renamed |
| `messages.automatic_modes`, `reference_old_s`, `names_private` | none | departure: Network, Transport and Application rules that the manual's voice plan does not have. "AMD Allowed" is about receiving AMD text, not about automatic sends |
| `messages.originator_prefix`, `messages.channel_designator` | none | departure: ours are the service's identity on a composed message, from ACP 127(G) rather than the manual. Both are optional |
| `receive.scan_plan` | "Scan Set (AKA Channel Group or Scan List)" (ch. III 1(6); App. E "Channel Group"; App. F "Channel Group Report"; ch. V 1.b(2)) | renamed: the HF MIB name is `hfChannelSetTable` (`docs/station-controller.md`) |
| `receive.schedule_source` | "Operational windows", "Designated operating times" (ch. V 1.a(4), 1.c(2)) | renamed |
| `receive.park_channel`, `overflow_engine`, `trim` | none | departure: how this station uses its radios and its compute. The manual's "Maximum Scan Channels" is a network value that the trim changes for this station only |
| `data.*` | none | departure: where the station keeps its records (Network management, MIL-STD-188-141B D.4.4). No plan carries them |

The manual's parameters that no column of ours holds, and where each is today:

- **The channel matrix** (App. E table E-1; App. F channel report) is the channel table of record
  (`docs/station-controller.md`, "The channel table"): "Channel" is `label`, "Frequency" (App.
  F: "RX Freq", "TX Freq") is `dial_hz`, and "Mode" or "Modulation" is `mode`. Bandwidth and RX
  Only are the service columns above, and Comsec is the service's `messages.encryption`. Power,
  AGC and Hail Key have no column.
- **The address matrix** (App. E table E-2; App. F network report) is the core's address list
  (the book, the core's `docs/api.md`). "Net Address" (ch. III 1(13)) is a book collective.
- **Scan Rate** (ch. III 1(14), "AKA Scan Minimum Dwell") is the scan plan's `dwell` line, not a
  column (`plans/amateur/hfn`: `dwell 2.0`).
- **ALL Call, ANY Call, AMD Allowed, Auto Display AMD, Key to Call, Activity Timeout, Listen
  Before Transmit, LQA in Call, Maximum Scan Channels, Maximum Tune Time, Sounding** (ch. III 1
  and 2; App. E table E-3; App. F "ALE Configuration"): not in the table. ALE linking is stage 4
  ([1], stage 4). These are the columns a service's table would gain then.
- **Radio Silence** (App. F, "Configuration") is EMCON, a station setting, not a service column.

**The service flag against the UIA of FTR 1047/3 [7].** The core's address list carries a
`service` on every entry. FTR 1047/3 9.4.5.2 has each agency register a unique identifier address
(UIA) of three letters, and its stations put it in one word of their ALE addresses. The FTR
recommends the station's own word first and the UIA second. Used alone, the UIA serves as a net
address.

| Our field | FTR 1047/3 | Verdict |
|---|---|---|
| a book entry's `service` | the UIA word in the address (9.4.5.2, 9.4.5.2.1, 9.4.5.2.2) | departure: the same job, naming the organisation an address belongs to, held beside the address rather than inside it. The FTR does not require the UIA in every address: "The UIA is not required to be used in all addresses", and an agency "may elect not to use a UIA" (9.4.5.2). Amateur addresses may be call signs. Words that begin with A, K, N or W are reserved for official call signs (9.4.5.3.3.3), so amateur addresses carry no UIA. A flag on the entry works for every service, and a UIA can only check it where a service uses one |
| a service with a UIA | an agency's registered UIA (9.4.5.2, 9.5) | not built. Whether MARS addresses carry a registered UIA is NOT DETERMINABLE from the library. The station's MARS address plan would answer it |
| a net address of a service (a book collective) | the UIA alone as a call (9.4.5.2, 9.4.5.2.1) | same use, where the service has a UIA |

**Proposed, and not made in code** (put to the coordinator, roadmap #18, stage 2):

- `receive.scan_plan` to `receive.scan_set`: the manual's name and the HF MIB's `radioScanSet`.
- An optional `uia` column under `messages`, holding three letters or `null`. With it, the core
  checks that a book entry's address carries its service's UIA in its second word.

## The harness: every service end to end (all layers)

`tests/test_harness_services.py` runs traffic for every service through the real programs, on
one host with no radio. Roadmap #18, stage 2, done-when: "the harness adds a third service with
a table file, addresses and channels only, with no code change". The harness names no service
in code. It installs every service it finds in data:

- the public files of the repo: `plans/services/`, `plans/channels/` and each table's scan plan;
- its own data fill, `tests/fixtures/harness/`, laid out as the repo is. It holds a third
  service, `drill` (its table, its channel table, its scan plan, its book in
  `book/<service>.csv` and its call in `local/<identity_file>`), and a made-up MARS table on
  made-up dials. Every value there is a test value.

A third service is five files: the table, the channel table, the scan plan (`receive.scan_plan`
must name one), the book and the call. No code changes.

The harness runs the stage 1 rehearsal's programs (the core, the station controller, gale-key
and gale-tx's backend, `tests/test_rehearse_sis.py`), the scanner's launcher with `ale-scan` on
replay files, and the LQA records launcher. Then it shows each of these:

- every table loads, and the core binds a SIS socket for each service;
- one message of each service is keyed on that service's park channel and ends `sent`;
- a message of one service to a station of another is refused as a crossing, before the y;
- each service's received words land in its own `data.word_log`, with only its own channels; the
  core's `word_feed` of that service and its LQA database hold only its own traffic;
- `scan_trim` is refused for a service with no trim rule. For each service whose table has
  `trim: auto_only`, the next cycle hears only its `auto` channels;
- a service the operator turns off (the core's settings row `services`, which the core gives the
  controller as `services_on`) leaves the scan, and the next cycle writes nothing to its log.

## Settled choices

- **`PLAIN`** is the format id: the operator's text alone, unsigned (the core's `docs/api.md`,
  "Services").
- **`waveforms`** is `["110a", "ale"]` for amateur. Only `110a` is built by the controller until stage 4.

## References

[1] A. Pennington, "MSC roadmap v2.2," greybeard-ale issue 18, GitHub. [Online]. Available:
https://github.com/Alex-Pennington/greybeard-ale/issues/18

[2] A. Pennington, `tools/gale_key.py`, greybeard-ale, GPL-3.0, main at a23b49b.
https://github.com/Alex-Pennington/greybeard-ale

[3] A. Pennington, `docs/gale-tx.md`, greybeard-ale, GPL-3.0: "Guards, in the order they are
checked" and "Files".

[4] A. Pennington, `docs/amateur-world.md`, greybeard-ale, GPL-3.0: "Store", "Keys" and "What
the scanner emits".

[5] *Interoperability and Performance Standards for Medium and High Frequency Radio Systems*,
MIL-STD-188-141B, Appendix D, "HF Radio Networking," U.S. Department of Defense, 1999.

[6] *Multi-Service Tactics, Techniques, and Procedures for the High Frequency-Automatic Link
Establishment (HF-ALE) Radios*, FM 6-02.74, MCRP 3-40.3E, NTTP 6-02.6, AFTTP(I) 3-2.48,
COMDTINST M2000.7, September 2003: chapter III, chapter V, Appendices E and F.
`/home/rayven/msc-handoff/standards/n2ckh-library/ALE-SEPT-2003.pdf` on saga.

[7] *High Frequency Radio Automatic Link Establishment Addressing and Registration*, Federal
Telecommunications Recommendation 1047/3-1998, National Communications System, 6 March 1998:
section 9.4. `/home/rayven/msc-handoff/standards/n2ckh-library/FED-STD-1047.pdf` on saga.
