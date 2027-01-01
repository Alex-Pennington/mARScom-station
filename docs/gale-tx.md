# gale-tx: 110A, 110B Appendix C and 110D burst WAVs

`tools/gale_tx.py`, installed as `gale-tx`. It turns a payload file into 8 kHz audio for a
radio's audio input. It writes a file and nothing else: it keys no radio and opens no audio
device.

## Command

```
gale-tx --waveform 110a --mode MODE --in PAYLOAD.bin --out BURST.wav
gale-tx --waveform 110d --mode D7S --in PAYLOAD.bin --out BURST.wav
        [--carrier 1800] [--level-dbfs -6] [--lead-ms 200] [--tail-ms 200]
        [--service S]
```

| argument | meaning |
|---|---|
| `--waveform 110a`, `--waveform 110b-appc` or `--waveform 110d` | MIL-STD-188-110A serial tone, MIL-STD-188-110B Appendix C (STANAG 4539), or MIL-STD-188-110D Appendix D at 3 kHz. |
| `--mode` | `75S 75L 150S 150L 300S 300L 600S 600L 1200S 1200L 2400S 2400L 4800S`, or the Harris modes `600H 1200H` |
| `--in` | the payload bytes, LSB first for 110A and Appendix C, MSB first for 110D |
| `--out` | the WAV to write; replaced only when the whole burst is ready |
| `--carrier` | carrier, Hz, 1200 to 2800 (default 1800, what `m110a_rx` expects) |
| `--level-dbfs` | peak level of the burst, dBFS, -60 to 0 (default -6) |
| `--lead-ms`, `--tail-ms` | silence before and after the burst, 0 to 60000 ms (default 200 each) |
| `--service` | the service of the item the burst carries, a service's name (`docs/services.md`: `a-z`, `0-9` and `-`, starting with a letter, at most 16, never `both`). `--world` is read as `--service` for one release |

### The service (Physical; #18 section 2)

A send carries its own service. The station-wide transmit world retires (#18 section 2,
"Consequences"), and with it `--tx-world`: gale-tx refuses it as an unknown argument (exit 2).
`--service S` tags the burst: the JSON line carries `"service"`, and `"world"` with the same
value for one release. gale-tx is installed alone and reads no table. Whether a service may key,
and where, is the station controller's decision from the service's table, made before the key
(`docs/station-controller.md`). Without `--service`, gale-tx writes the WAV untagged, as
before. gale-voice passes it through (`gale-voice send --service S`), and gale-term's Voice
view sets it. `tests/test_gale_tx.py` tests it, with a stand-in backend; `tests/run_all.py`
runs it as `gale_tx_world.tests_ok`.

## Output

8000 Hz, mono, 16-bit PCM WAV with lead silence, one whole message and tail silence. The 110A message is
the preamble, the data, the 110A EOM `4B65A5B2`, the 144-bit flush to the end of the
interleaver block. At 75S and 75L the data is the 75 bps Walsh sets with no probes,
and the message ends the same way. `m110a_rx` returns the payload bit-exact with
`success=1 eom=1` and `bytes` equal to the payload length.

On success it prints one JSON line on stdout:

```
{"out": "BURST.wav", "mode": "2400L", "bytes": 120, "seconds": 10.2, "sha256": "<of the WAV file>"}
```

With `--service S`, the line also carries `"service": "S"`, and `"world": "S"` for one release.

`seconds` is the length of the WAV, silences included.

## Exit status

| exit | meaning |
|---|---|
| 0 | the WAV is written; the JSON line is on stdout |
| 1 | a backend is missing or failed, or the file could not be written; message on stderr |
| 2 | the request is refused: a bad argument, an unsupported waveform or mode, an empty or unreadable payload, a payload that holds the EOM bit pattern, or a `--service` that is not a service's name; message on stderr |

On a non-zero exit, nothing is written to `--out`.

## How it is built

- Standard modes: `m110a_tx_file` (`tools/m110a_tx/`, built against the modem source
  in this repo, `third_party/m110-modem`) at 48 kHz. The modem from 6014ff1 on ends the
  message itself: the EOM 4B65A5B2, the 144-bit flush and zeros to the end of the interleaver
  block (at 4800S, to the end of the data segment). `m110a_tx_file --ending` prints
  `eom+flush`, and gale-tx then gives it the payload only. An older `m110a_tx_file` has no
  `--ending` (it exits 2), and gale-tx appends the EOM and flush to the payload for it. Either
  way the message has one EOM. A carrier other than 1800 Hz is a frequency shift of the
  analytic signal.
- 75S, 75L: the same `m110a_tx_file`, built against the modem at d787ae9 or later. Its
  ModemTX sends 75 bps through `m75::encode_symbols` and ends the message with the EOM, the
  144-bit flush and zeros to the end of the 10x9 or 20x36 interleaver block. That is the
  modem's `m110a_tx --mode 75S/75L` transmission, sample for sample, after the 288 leading
  symbols that `m110a_tx_file` sends in every mode. An `m110a_tx_file` built against an
  older modem refuses 75 bps, and gale-tx exits 1 with its message.
- 600H, 1200H: the modem repo's `m110a_tx` at 48 kHz, which sends its own 110C EOM and flush,
  at the carrier asked for.
- Both go 48 kHz to 8 kHz through a 481-tap, 3.4 kHz low-pass FIR (Kaiser, beta 8.6), and are
  then scaled to the peak level.

Backend paths: `GALE_M110A_TX_FILE` (default `~/.local/lib/greybeard-ale/m110a_tx_file`) and
`GALE_M110A_TX` (default `~/.local/lib/greybeard-ale/m110a-build/bin/m110a_tx`).
On saga, the dev installer `scripts/install_dev_modem.sh` builds `m110a_tx` and `m110a_rx` there from `third_party/m110-modem`, installs gale-tx as `~/.local/lib/greybeard-ale/gale_tx.py` and links
`~/.local/bin/gale-tx` to it, and builds `m110a_tx_file` there from the same modem tree.
`tools/m110a_tx/build.sh [MODEM_TREE] [OUT_DIR]` builds `m110a_tx_file` into `OUT_DIR`
(default `~/.local/lib/greybeard-ale`).

## Not supported

- **4800L.** 110A 4800 bps is uncoded and has no long interleaver. Use 4800S. Exit 2.
- **2400V** (digital voice): not offered.
- **A payload that holds the EOM bit pattern** at any bit offset. `m110a_rx` ends the message at
  the first EOM it finds, so the payload would come back cut. Exit 2.
## 110D Appendix D

Use `--waveform 110d --mode D7S` or `--waveform 110d --wid 7 --interleaver S`.
Mode names are `D<wid><U|S|M|L>`. Table D-XV permits S, M and L for WID 0
and all four interleavers for WIDs 1–13. U maps to `us` in `m110d_tx`.
`GALE_M110D_TX` selects that binary and defaults to
`~/.local/lib/greybeard-ale/rx-sched/bin/m110d_tx`.

The backend takes the original payload bytes, appends the Appendix D MSB-first
EOM, and zero-fills the last interleaver block. gale-tx rejects payloads with
a premature EOM in that bit order. Carrier, peak level, silence, mono 8 kHz
PCM and the JSON result use the same contract as 110A.

## Proof

`tests/gale_tx_loopback.py`, the run_all row "gale-tx loopback". For every mode: payload ->
gale-tx -> WAV -> `tools/m110a_check.py` with `m110a_rx` -> payload bit-exact,
`success=1 eom=1`, clean and with white noise at 10 dB SNR in 3 kHz. 4800S is tested
in noise at 18 dB, not 10: it is uncoded 8PSK, and 10 dB is below what it carries. With
RRC pulses (ModemTX's default from 6014ff1) the modem measures BER 0 at 18 dB, against
5e-7 in theory (the modem's `docs/TX_CHAIN.md`, 4800S BER table). 75S and 75L are tested in
noise at -5 dB. Through `m110a_rx` the modem measures 6 of 6 exact at -6 and -5 dB for both,
and 5 of 6 for 75S at -7 dB (the modem's `docs/m110a-75bps.md`, the m110a_rx table). Their
payloads start with the test prefix `DE AAM402 `. It also checks `--carrier 1500` for one
mode of each backend, and the refusals and their exit status.

# gale-key: the station's one keying service

`tools/gale_key.py`, installed as `gale-key` and run as `gale-key.service` (design v1.9, TRANSMIT
/ LIVE KEYING). Every key on the station goes through it: on air, on the dummy-load bench, and
Alex's first on-air key. Nothing else keys the radio. The HFN scanner and Mercury receive only.

**Where it runs.** gale-key runs on the station, Gangleri (Alex, 2026-11-26: everything stays on
Gangleri). That covers its installer, its unit, the channel table it keys and the dummy-load
interlock. No host is named in its code. The host that may key is whichever host it is installed
on: the host file is there and the service runs. A dev or bench rig is simply another install of
the same service, not a special case.

## PTT

- **The PTT line** is RTS or DTR on the interface's second port. On the SCU-17 that port is the
  Standard COM port, USB interface 01. Interface 00, the Enhanced COM port, carries CAT. The line
  must match switch S1001 inside the SCU-17. A hardware kill switch can go on that line.
- **The fixed names.** `tools/udev/99-greybeard-scu17-ports.rules` names the SCU-17's ports by
  vendor, product, interface and the CP2105's serial number (required: the CP2105 is a generic
  chip, and its stock 10c4:ea70 ID alone would match any CP2105 device):
  `/dev/scu17-cat` (interface 00) and `/dev/scu17-ptt` (interface 01). gale-key opens these by
  default, never a ttyUSBn. gale-rx uses the same names. The CAT port gets an ACL entry for the
  station user. The PTT port's device node itself (the symlink only points at it) is
  `root:gale-ptt 0660`, assigned with `:=` on every event, so no later rule can return it to
  `dialout`, which the station user is in. No user is in `gale-ptt`, as a member or by primary
  group. The service gets the group as a supplementary group, so nothing else on the host can open
  the port.
- **The other line is held low from boot.** This is the rule plus the service, not a oneshot.
  Opening a Linux tty raises DTR and RTS inside `open(2)` unless the tty's saved speed is B0, so
  any opener keys the radio on both lines. The service therefore opens the port exactly once, when
  it starts. It does that at boot (`WantedBy=multi-user.target`) and when the port is added (the
  rule's `SYSTEMD_WANTS`, on `ACTION=="add"` only: a `change` or `bind` event never starts it). Its
  first act clears both lines. It then sets `TIOCEXCL`, so a later open (except root's) is refused
  before it reaches the driver. It then sets B0 and HUPCL and reads them back; if they did not
  take, the port is not held and nothing keys. B0 lowers both lines on the CP2105 and is saved, so
  the next open (a restart of the service) does not raise them. HUPCL makes the last close lower
  both lines, so if the service and its watchdog both die, the lines drop. It holds the
  descriptor, both lines low, for as long as it runs. A oneshot would clear the lines and exit,
  and that holds nothing. Nothing is ever written to the PTT port. Only the modem-control ioctls
  and the termios calls touch it.
- **Before any process opens the port** (from USB enumeration at boot or plug-in until gale-key's
  open), the lines are whatever the CP2105 drives with its UART closed. No software sets them in
  that window:
  - A udev `RUN` cannot hold a port open, because udev kills long-running RUN programs. A RUN
    that opened the port to clear the lines would itself raise both of them inside `open(2)`.
  - A oneshot unit has the same problem, and after it exits the port is closed again.

  So the rule does the earliest thing that helps: the port's own uevent starts gale-key, which
  holds it. The open's raise lasts only until the clear, the service's next call after `open(2)`:
  milliseconds, not the length of a key. On a restart it does not happen at all, because the saved
  speed is B0. Step 5 of the install procedure checks the closed-port window on Gangleri with the
  radio's TX indicator, at boot and at plug-in, before any on-air key. Inference, not measured: the
  CP2105 keeps its pins in their configured reset state while its UART is disabled. If step 5
  shows the radio keying in that window, the fix is in the CP2105's own port configuration
  (Silicon Labs' reset latch settings), not in software here. That would be a hardware decision
  for Alex.
- **CAT PTT is retired.** PTT is the hardware line only (station design v1.9). The service
  refuses to start with `cat-ptt = on` in the host file, and refuses every key while the keying
  file asks for CAT PTT. gale-key never opens the CAT port, which is the controller's.
- **Never VOX.** gale-key has no VOX path.
- **Never 0xBE.** gale-key writes no CAT at all. `tools/cat_guard.py` is the controller's guard:
  `check_frame(frame)` returns the frame as bytes, or raises `ForbiddenFrame` (a `ValueError`)
  when 0xBE is in any position. The module is pure: importing it changes nothing, starts nothing
  and opens nothing. gale-rx imports it for its own CAT writes.

## Under the station controller

gale-key is Physical only: the PTT gate under the station controller, gale-rx, the link
controller that owns the one radio. The controller's design is `docs/station-controller.md`. It
is the interface of record, and this section only says what gale-key does with it: "Network
messages", "The send sequence" step 6 and "What gale-key keeps".

- **Orders come from the controller only.** A `prepare`, `key` or `grant` is accepted only when
  the peer on the socket (`SO_PEERCRED`) runs in the controller's systemd unit, which is
  `controller-unit` in the host file (default `gale-rx.service`). gale-key compares the whole
  path: the one `0::` line of `/proc/<pid>/cgroup` must equal the unit's control group. It asks
  systemd for that (`systemctl show -p LoadState -p ControlGroup UNIT`) when it starts and,
  until it has an answer, again. It asks the system manager. It asks the user's manager
  (`--user`) only when the system manager has no unit of that name (`LoadState=not-found`).
  So on a station with a system unit, a unit of the same name anywhere else, such as a user
  unit made with `systemd-run --user --unit=gale-rx`, is not the controller, also while the
  system unit is stopped or systemd does not answer. Where the controller is a user unit (no
  system unit of that name), any process of the station user can start a unit of its name.
  Anything else is refused with "orders come from the station controller only: the peer does not
  run in gale-rx.service". `status`, `revoke` and `unkey` stay open to the station user.
- **The controller may start after gale-key.** While systemd names no control group for the
  unit, gale-key refuses every order from the controller, and `status` says so
  (`controller_cgroup: unresolved`, and why in `why_not`). The steps on the screen are refused
  too: they come from the controller. gale-key then asks again, about each 2 s and once for each
  order that arrives, never while keyed. No restart of gale-key is necessary. A group that it
  found is kept until gale-key stops; a restart of the controller gives the unit the same group.
  The installed unit is ordered `After=gale-rx.service`. It has no `Wants=`, `PartOf=`,
  `Requires=` or `BindsTo=` on gale-rx: gale-key keeps holding the PTT port low whatever gale-rx
  does, and never starts a controller that was stopped.
- During [UPS shutdown](gale-power.md), gale-key refuses new orders and ends any key
  on its next recheck.
- **No exception for root.** The confirm-dummy-load and first on-air steps are on the operator
  kiosk's screen, and the bench and confirm-PTT steps are made in the engineering kiosk
  (test-menu choice e12), through the core ("The steps on the screen", below). Their orders come from the
  controller like every other. The root peer exception of Tyr's ruling on #18 Q1 (`sudo gale-key
  --bench` and `--first-on-air`) is retired with the root CLI steps. A `bench` or `first` prepare
  or key from a root peer outside the controller's unit is refused like any other.
- **The service comes with the order.** There is no transmit world. Every rule that differs
  between services is read from the service's table (`docs/services.md`) through
  `tools/services.py`, loaded once at start. An order whose service has no table is refused:
  "no table for service `S`".
- **gale-key never writes CAT and never tunes.** CAT PTT is retired. Just before PTT on, gale-key
  asks the controller `{"cmd":"radio"}` on `rx-socket`. It keys only when the reply's `dial_hz`,
  `mode`, `channel`, `service` and `claim` are the order's. Otherwise it refuses "the radio is not
  where the order says (the station controller reports another dial, ...)", naming what differs
  and never a value. No answer within 1 s gets "the station controller isn't answering".
- While keyed, gale-key answers `{"cmd":"status"}` at once with `"keyed": true`, and any other
  request with "busy: keyed".

## Guards, in the order they are checked

0. **The operator's y** (below): the key carries an unspent token for exactly this item, or names
   a standing grant, or is the controller's operator air key with no token (lean SIS, below).
1. The PTT port is held and both lines read low.
2. **The keying file** (the core's `keying.json`) names a PTT line. A `cat_ptt` of true is refused,
   because CAT PTT is retired. Missing or bad, nothing keys.
3. **EMCON is off**, by the core's own `status` on its local API (127.0.0.1:4100). A core that
   does not answer means nothing keys.
4. **The service** has a table, and its table has `transmit`.
5. **The ID call.** When the table sets `station_id` or `listen_only_without_call`, the service's
   `identity_file` (under the station's `local/`) must hold an address that matches its
   `call_pattern`. Without one the service listens only. A net address never matches. A MARS key
   never needs the amateur identity file.
6. **The markers.** A bench key needs the dummy-load interlock, written within the last hour. An
   on-air key needs `PTT_CONFIRMED` for the PTT line in use, and `ON_AIR_ENABLED` (see Files).
7. **The channel** is in the channel table of record (the core's channel plan) as a channel of
   the order's service, and inside HF. All digital traffic is upper sideband, and the radio's DIG/U
   menu is the operator's (Alex, 2026-11-26): only a row declaring `USB` keys, in DIG (the DATA
   jack), which must be the table's `default_mode`. A row declaring LSB, AM, DATA or anything else
   is refused, "channel L is not a USB channel", as the controller refuses it.
8. **The table's radio rules.** The passband (the dial, and `passband_hz` above it) lies inside
   `bands_hz` and `data_segments_hz`. An automatically controlled key's passband also lies inside
   `auto_segments_hz`. A bench key and the first on-air key are local.
9. The order names the controller's `claim` on the radio.
10. The audio is mono 16-bit at 8 or 48 kHz, and peaks at no more than -6 dBFS (louder is refused,
    never scaled).

The playback deadline follows the measured WAV length including any ID plus
1 s. The watchdog keeps its extra 2 s. Where a service requires a CW ID, every key includes it because
the next key has no known upper bound.
A player that ends by itself more than the same 1 s before the audio's length is a failure (exit 4) that
names the sound card: a card cannot take the audio faster than its length. A bench key that ends so does
not count.

**Rechecked while keyed.** Just before PTT on, and every 1 s while keyed, gale-key reads the
keying file again (the PTT line must be the same), the core's EMCON and the service's ID call.
Any change cuts the key (exit 4, PTT off sent).

## The operator's y

**Lean SIS** (Alex, #18 D11 and D13): the operator's y is checked in the kiosk and the core. The
controller orders an operator's send as `{"cmd":"key","kind":"air","control":"local","final":true,
"wav","wav_sha256","service","channel","claim"}` with no token, and gale-key runs every other gate
on it: the table, EMCON, the approvals, the ID and the radio check
before PTT. A token-less order is taken only from the controller's unit, only as kind `air` under
`control: local`; anything else needs a token or a standing grant. The bench and first on-air
steps keep their token.

**The order names its bytes.** Every key order from the controller carries `wav_sha256`: the
sha256 of the WAV, 64 lowercase hex digits, which the controller takes when it builds the burst.
gale-key reads the WAV once and refuses the order unless those bytes' sha256 is the order's ("the
WAV is not the one the order names"). It makes the audio it keys from the bytes it hashed, and
never reads the file a second time. An order without `wav_sha256` is refused. Only a step's key of a tone
(a `bench` or `first` key) carries none: its token binds the tone, as before.

The steps on the screen keep their token too ("The steps on the screen", below): a `bench` or
`first` key carries the token of its own prepare, and the typed answer to its question in
`confirm`.

With a token, the controller's `prepare` asks gale-key to prepare. gale-key runs every gate and answers with a
one-shot `token` and what the y confirms: `kind`, `service`, `channel`, `control`, `id` (whether
the service sends an ID) and `ptt`. The radio does not move for a prepare, so the claim is not
needed yet. The token is bound to the SHA-256 of the audio (or the tone's parameters), the
service, the channel, its frequency and mode, the PTT line, the kind, the control and the
`final` mark. It lives only in memory. The key carries it after the operator's y. gale-key spends
it on first use, whether the key is then made or refused. It refuses a key with no token, a token
used before, one over 120 s old, one under 0.5 s after the prompt, or one for another item. At the
key, gale-key reads the WAV once: those bytes are hashed against the token and are the bytes
played.

### Standing grants (automatic sends)

A standing grant is per service and per mode. The modes are `machine`, `routing` and `auto_qsl`,
and a service may be granted only a mode its table lists in `messages.automatic_modes`. The
controller sends `{"cmd":"prepare","kind":"standing:M","service":S}` when the operator turns the
mode on. The gates are: the PTT port, the keying file, EMCON off,
the ID call, and the PTT and on-air markers. After the y the controller
sends `{"cmd":"grant","mode":M,"service":S,"token":T}`, under the same token rules as a send.
A key then names `"standing": M` in place of a token. It must be an on-air key under automatic
control, in the grant's service, and it still passes every other gate.

`{"cmd":"revoke","mode":M|"all"}` revokes, in every service or in the one `service` names.
gale-key also revokes on its own, on every request and every 2 s. EMCON on, a silent core, or an
unreadable keying file each revoke every grant. Grants live in memory, so a restart drops
them. The `amateur_auto` grant is gone: the table's segments and `automatic_modes` decide.

## The station ID

The amateur table carries no station ID (`station_id` is `null`, Alex, 2026-11-29): the 2G ALE
sounding identifies the station (MIL-STD-188-141B). What follows is what gale-key does for a table
that sets one.

When the service's table sets `station_id`, the call from its identity file goes out at the end of
every key because the next key has no known length. Only the key kinds in `counts` count as an ID,
so a bench ID never does. The ID is stamped when it is sent, at the end of a key that ran whole,
on the monotonic clock. The form is `cw`, at the table's `wpm`, `tone_hz` and `level_dbfs` (at
most -6 dBFS), after `gap_s` of silence. A form gale-key cannot make is refused.

**The watchdog and the bounded unkey** work as in stage 6a. While the radio
is keyed, every catchable signal is blocked and taken in the wait loop, which unkeys. PTT off has
a 1 s budget. The watchdog holds a duplicate of the PTT port's descriptor and never opens the
port. If the service ends without saying "unkeyed", or the playback deadline plus 2 s passes, the
watchdog clears both lines. The service stops cleanly on SIGTERM: a key in progress is cut, the
lines are cleared, then the service exits.

**An unkey cuts a key in progress.** The unkey socket (`/run/gale-key/unkey.sock`) is polled every
pass of the keyed wait loop. `gale-key --unkey` goes there.

## Threat model (known limit, Alex 2026-11-26)

Alex's ruling, in the question dialog: "Accept as a known limit". Everything running as the
station user is trusted. The approvals and the operator's y guard against mistakes, not against
software on the box. So any process running as the station user:

- can write CAT PTT (`08`) to `/dev/scu17-cat` (the station user's ACL on the CAT port);
- where the system manager has no unit of the controller's name, can run itself under a user
  unit of that name (`gale-rx.service`) and so pass the order check, which guards against mistakes, not against the station user;
- can SIGSTOP the service while it is keyed;
- names the standing mode a key goes under (the caller names it; gale-key cannot tell machine
  mode from routing);
- is believed as the core when it answers on port 4100;
- with the station user's passwordless sudo, can make the root markers;
- can ask the core's local API for a step, as the kiosk does. The core's own client check is stage 3
  item 2's question (ROADMAP section 7); until it has one, the step's question and typed answer
  guard against mistakes, not against software on the box.

## Files

**The host file**, `/etc/greybeard-ale/gale-key.conf`, holds the host plumbing and is written by
the installer:

```
ptt-port = /dev/scu17-ptt
ptt-line = rts            # the installer's record; the keying file's value is the one used
cat-ptt = off             # on: the service refuses to start (CAT PTT is retired)
audio-card = CODEC
station-dir = /home/USER/greybeard-ale
state-dir = /var/lib/gale-key
socket = /run/gale-key/key.sock
unkey-socket = /run/gale-key/unkey.sock
rx-socket = /run/gale-rx/control.sock          # the controller's control socket: its radio request
outbox = /var/lib/gale-rx/outbox               # the controller's spool (the installer's default; --outbox)
# optional: controller-unit (gale-rx.service), keying, core-api,
#   approver-socket (/run/gale-key-approver/approve.sock), keyer-unit (gale-key.service),
#   keyed-dir (STATE-DIR/keyed: where the 48 kHz copy each key plays is written, and removed after the key)
```

On the stations the host file is a bare file. Its `outbox` is the RAM outbox `/run/greybeard/tx`, and its `keyed-dir`
is `/run/greybeard/tx/keyed` ("Outgoing audio in RAM", below).

### Outgoing audio in RAM

Issue #98, ruled by Alex on 2026-12-02: *"Outgoing audio only"*. Every outgoing burst is written and read in
`/run/greybeard/tx`, a tmpfs, so a key neither reads nor writes a disk. Recordings are never there: the recording
buffer stays on the root disk, and the mover lands it on the store as before (`docs/rx-scheduler.md` 7a).

**Why.** Until #98, Gangleri's `outbox` was `/srv/greybeard-store/greybeard-ale/gangleri/core/outbox`, on the store's
spinning disk. That is the disk the mover copies recordings to and fsyncs. The controller wrote each burst there, and
gale-key read it back just before PTT on. On 2026-12-02 one ALE answer took 472 ms from its order to KEY-UP, against
231-278 ms for 39 of 41, and the mover was running during both slow answers that day.

**What is in it:**

| Path | Written by | Read by | Station |
|---|---|---|---|
| `/run/greybeard/tx/` (gale-key.conf's `outbox`) | the controller: `sis-*` bursts, ale-link's frames, the 5066 node's `arq-*` frames; gale-key's `BURST.key.json` results and `sent/`, `refused/` | gale-key, once per key | Gangleri |
| `/run/greybeard/tx/keyed/` (`keyed-dir`) | gale-key: the 48 kHz copy, with the ID when due | the player; removed after the key | Gangleri |
| `/run/greybeard/tx/unit-tx/` (gale-rx.conf's `unit-spool`) | the controller: the 857Draws unit's bursts | draws-send, which copies each to the Pi | Har |
| `/run/greybeard/tx/appa-tx/spool.wav` (`appa-tx-spool`, the unit's `--spool`) | the Appendix A transmitter (`m110_lan --tx-out`) | the controller, which builds the `arq-*` frame from it | both |

**The tmpfs.** The mount unit `run-greybeard-tx.mount` is a bare file (`ram/run-greybeard-tx.mount`), because its
size and its owner's uid are station values. It mounts a tmpfs at `/run/greybeard/tx` with mode 0700, owned by the
station user, and with `nosuid`, `nodev` and `noexec`. `deploy_station.sh --fresh` writes it, starts it (or remounts it
at a new size) and enables it ("A fresh station" in `docs/deploy-station.md`). gale-rx, gale-key and the Appendix A
transmitter need it (`RequiresMountsFor=/run/greybeard/tx`), so none of them starts before it.

**Its size.** The size is the bare file's `size=`, and `--fresh` refuses anything outside 16M to 256M
(`fresh_station.py`, `TX_RAM_MIN_MB` and `TX_RAM_MAX_MB`). The stations use 64M.
A burst leaves the outbox once its
send or frame is answered (`remove_spool`, also from `ale_ctl.py` and `arq_ctl.py`). tmpfs takes RAM only for what it holds.
No minimum RAM for the appliance is stated anywhere in this repo, so the size is not derived from one. A full tmpfs
fails the next burst's write, and that burst is not keyed: a message from the core is refused with the reason (the
build's `OSError`, in `build`). Nothing else on the station shares the tmpfs, so nothing else is affected.

**At power loss.** Only outgoing bursts not yet sent are lost, and what was in RAM was lost with the processes that
would have sent it:
- **A message from the core (`sis-*`).** The controller holds each send in memory, so the send ends at power loss
  whether or not its WAV survives. Before #98 a WAV that survived on the disk was never sent after a restart either:
  the controller's start removes its own burst files older than any key (`sweep_spool`). What the core does with
  that message after a restart is the core's state, in phoenix_nest_mars, and this repo does not establish it.
- **An ALE frame.** ale-link renders it when it sends it, and the link ends at power loss. 141B's own retries, the
  calling station's and the next scan, take it from there.
- **An ARQ frame.** The 5066 node's state is in memory. Its peer times out and the link is made again.
- **A key in progress.** At its next start, gale-key gives a key that went up and has no result a `refused` result
  ("gale-key restarted mid-key; may have partly transmitted"), as before. The result file is written in the empty
  RAM outbox, where nothing reads it again.

`approver-socket` and `keyer-unit` are the approver's ("The steps on the screen"): the socket the
service asks it on, and the unit whose control group it takes requests from.

`channel-plan`, `amateur-plan`, `dig-sideband`, `identity`, `mode`, `cat-port`, `cat-baud` and
`cat-backend` are retired. The installer writes none of them: `--channel-plan` and any other
`--*-plan` option are taken and ignored for one release, with a NOTE, and the channels come from
the station controller (`docs/station-controller.md`, "The channel table"). A host file an older installer wrote still loads: gale-key reads none of them, and lists
them in `status` as `retired_host_keys`.

**The service tables** are read once at start through `tools/services.py`, from
`/etc/greybeard-ale/services` (`docs/services.md`). `status` lists each service and any table the
loader refused.

**The keying file** is the core's (phoenix_nest_mars appliance-core `docs/api.md`, "The keying
file", core ask 36): `GALE-DIR/keying.json`, that is `~/greybeard-ale/local/keying.json`, mode
644. The core writes it whole at start and on every change of a keying setting:

```json
{"version":1,"ptt_line":"RTS"|null,"cat_ptt":false,"world":"both",
 "tx_world":"mars","engineering_readouts":false,"station":"CALL","updated_at":UNIX}
```

- gale-key reads it again on every request and every second while keyed. It reads `ptt_line` and
  `cat_ptt` only: `world` and `tx_world` are the core's own.
- Missing, not JSON, not version 1, with no PTT line, or with `cat_ptt` true: nothing keys.

**EMCON** is the core's `{"cmd":"status"}` reply on 127.0.0.1:4100 (`core-api`): `emcon` must be
`false`.

**The channels** come from the channel table of record, the core's channel plan (appliance-core
`src/channels.cpp`): a `PNA CHANNEL PLAN 1` line, then
`name|hz|mode|use|source|ant_rx|ant_tx|service|label`. A row's service is its 8th field as
written. A row without one names no service and is never keyed: it is never read as MARS or any
default. Only a row declaring `USB` keys, in DIG, with the passband above the dial; any other row
is refused. There is no amateur-plan overlay. A
frequency lives only in that file: gale-key never logs or returns one.

**The state directory**, `/var/lib/gale-key`, is `root:gale-ptt 3770`: setgid, and sticky, so a
`gale-ptt` writer cannot rename or remove root's markers. The station user cannot reach it; the
service writes the key log there through its supplementary group `gale-ptt`. **Markers** live
there. Only the root approver writes them (below), on a step made through the core, on the operator kiosk's screen or in the engineering kiosk. Each one
names itself (`marker = NAME`) and this host. The service only reads them. It believes a marker
only when it is a plain file (not a link) owned by root and writable by no one else, and names
itself and this host (and, for `PTT_CONFIRMED`, the PTT method in use), so a marker renamed into
another is not believed. The approver makes each marker new at a temp name and renames it into
place, never following or reusing what lies at that name.

| marker | written by | means |
|---|---|---|
| `DUMMY_LOAD_CONFIRMED` | the approver, on the dummy-load step (typed `DUMMY LOAD`) | the radio feeds a dummy load. It holds until it is cleared (the clear step, typed `CLEAR`) or the antenna setup changes, never by time ("The dummy-load interlock", below). Confirming it again is the same step |
| `PTT_CONFIRMED` | the approver, on the confirm-PTT step (typed `IT KEYED`) | a bench key on this PTT line (`rts` or `dtr`) ended cleanly within the hour, and an agent, walking the engineering kiosk, saw the station report that key (`attested = agent`). The clear step of the PTT line (`ptt_line_clear`, typed `CLEAR`) removes it |
| `ON_AIR_ENABLED` | the approver, when the first on-air step's key (typed `ON AIR`) ends with PTT off sent | the first on-air key is recorded, and an agent, walking the kiosk, saw the station report it (`attested = agent`) |

Each marker the approver writes carries `attested = agent` and `by = kiosk step` beside the fields
above (Alex, 2026-11-29, ROADMAP section 7 stage 3: "An agent, by walk"). A marker a root CLI step
wrote before the steps moved has neither, and is still believed: what it records is unchanged.

### The dummy-load interlock

Alex's ruling, 2026-11-30: *"the test uses the kiosk's root-held approval. Alex confirms DUMMY LOAD
once in the kiosk (SETTINGS > STEPS). It stays in force until the operator clears it or the antenna
setup changes."* So `DUMMY_LOAD_CONFIRMED` has no age limit and no day limit. It holds until one of
two things happens:

- **It is cleared.** The clear step (`dummy_load_clear`, typed `CLEAR`, below) has the approver
  remove the marker. Nothing keys into the dummy load until the dummy-load step is made again.
- **The antenna setup changes.** The marker records the antenna setup's hash when it is written,
  in its line `antenna = <64 hex>`. Every check (a bench key's, `status`, `steps`) works the hash
  out again from the station's tables, and a different one voids the marker: "the antenna setup
  changed since the dummy load was confirmed: confirm it again". A marker with no `antenna` line
  (one written before this rule) is void the same way, and so is one checked when the setup cannot
  be read ("the radio table ...: the antenna setup is not known").

**The antenna setup** is what the station's own tables say about where the keyed radio's output
goes, and nothing else (`tools/radio_mode.py`, `antenna_setup`, the one reader gale-key and
gale-rx share):

- the keyed radio's row of the radio table (`radio-table`, default
  `/etc/greybeard-ale/radios.json`; `docs/station-controller.md`, "The radio table"): the radio
  that transmits with `ptt` `gale-key`, or on a radio head the radio the controller drives. Its
  columns `radio`, `hfPortDescr`, `hfChannelType`, `transmit`, `driver`, `ptt`, `driver_file` and
  `radioActiveAntenna`. Its `modes`, `freq_range_hz`, `receive`, `radioScanSet` and
  `recordings_dir` are left out: they say what it is tuned to, how it is scanned and where its
  recordings land, not where its power goes;
- the `antennaTable` row its `radioActiveAntenna` names: the antenna, and the tuner in its
  `antennaModel`;
- the `patchConnectionsTable` rows naming one of its ports;
- the tuner ports channels transmit on: the set of `ant_tx` values (1 where a row leaves it out)
  in the channel table of record (`channels-dir`, default `/etc/greybeard-ale/channels`;
  `docs/station-controller.md`, "The channel table"), and the names of its files that could not be
  read. Adding a channel on a port already in use changes nothing; the first channel on another
  port does. With no table of record this part is null.

The radio table and every channel file are believed only when owned by root and writable by no one
else. Both are read again on every check, so an edit voids the confirmation at once, before any
restart. `radio-table` and `channels-dir` are host-file keys; the installer writes neither, and the
defaults are the paths the root installer writes.

**The key log** is `keylog.jsonl` beside the markers, mode 0660 whoever makes it. It records every
key-up, key-down, refusal, grant, outbox result and watchdog act, with UTC times. It names
channels by label and never carries a frequency or the call. It is opened without following a
link and without blocking; one that is not a plain file (a FIFO) is never read or written, and
the approver refuses it. The 48 kHz copy of the audio each key plays is removed after the key.

**The step times** (issue #98). Each key order carries the time of each step it took, in ms, in the
key log record that is written anyway: no extra write and no fsync of its own. Each value is the time since
the step before it, on the monotonic clock, from the order's connection on (`StepTimes` in `tools/gale_key.py`).
On 2026-12-02 one ALE answer took 472 ms from its order to KEY-UP against 231-278 ms for 39 of 41, and no
step said where the extra time went.

- **`key-up`, `t_ms`:** the steps up to PTT on, and `t_total_ms`, the order's connection to PTT on:

  | Step | What it times |
  |---|---|
  | `handle` | the request's read, and what `handle()` runs before the key: `refresh_grants` (the keying file, the core's status), the order's source and a pending outbox result |
  | `gates` | the order's gates: the grant or token, and `plan` (the PTT port's lines, the keying file, EMCON from the core's status, the ID call, the markers, the channel) |
  | `gates_controller` | inside `gates`, not added to the total: the station controller's channel report (`rx_radio`) |
  | `wav_read` | the burst WAV read once from the outbox, and its sha256 |
  | `checks` | the order's `wav_sha256` and binding checks, and the outbox burst |
  | `card` | the ALSA card's check (`/proc/asound`) |
  | `wav_write` | the 48 kHz audio made, with the ID when due, and written for the player |
  | `controller` | the station controller's radio report just before PTT on (`rx_radio`) |
  | `watchdog` | the watchdog's start, until it says ready |
  | `ptt_ready` | the PTT port's lines read low |
  | `recheck_keying`, `recheck_core`, `recheck_call` | the recheck before PTT on: the keying file, the core's status, the ID call |
  | `proc_checks` | the watchdog's poll and the thread count |
  | `ptt_on` | PTT on, read back high |

The local keyer queues the key-up record over a nonblocking socket. A writer started with the service syncs it,
so a slow log device cannot hold up the PTT lead, playback or watchdog. Once unkeyed, the
keyer waits for the writer before recording key-down. A restarted service waits for the
previous writer before reconciling outbox results.

- **`key-down`, `t_post_ms`:** after PTT on, `keyup_queue` (queuing the key-up record for its own writer), `lead`
  (the rest of the PTT lead, `PTT_SETTLE_S`), and `player_start` (the player's start). `t_post_total_ms` is
  PTT on to the player's start.
- **`refused` and `failed`:** `t_ms` holds the steps taken up to the refusal, so a slow refusal shows where its time
  went too.

## The core's outbox (appliance-core `docs/api.md`, "Transmit: written, then sent")

The core never keys and never talks to gale-key. It writes each burst to its outbox as
`BURST.wav` and hands it to the station controller, which orders the key
(`docs/station-controller.md`, "Network messages" and "The send sequence"). gale-key reads no
request file, and it never keys an outbox burst by itself.

For every key it is ordered for a `wav` in the outbox (`outbox` in the host file), gale-key writes
one result beside the WAV. A refused `prepare` writes none. A send the controller accepts and
never orders gets its result from the controller. gale-key writes `.BURST.key.json.tmp`, then
renames it to `BURST.key.json`:

```json
{"version":1,"burst":"BURST.wav","result":"keyed","why":"","at":"2026-11-26T15:00:00Z"}
```

- `result` is `keyed` only for a clean key: keyed, played whole, PTT off sent (exit 0). The core
  then marks the message `sent`.
- Everything else is `refused`, with `why`: a refusal at the key, a failure, a key cut short
  ("keyed, then cut short: ..."), and a PTT off that could not be sent. The core marks the message
  `failed`, and the operator can requeue it.
- **A restart mid-key.** Each key-up in the key log names its outbox burst. At start, a burst whose
  key went up and that has no result since gets `refused`, why "gale-key restarted mid-key; may
  have partly transmitted", so the core never marks it sent and never waits for it.
- The WAV then leaves the outbox, to `sent/` or `refused/`, so it can never be keyed a second time.
- A burst whose result the core has not yet read is refused at `prepare` and at the key, and that
  result is never overwritten.

## The service's interface (for the station controller)

The socket is `/run/gale-key/key.sock` (mode 0600, the station user's). A client sends one JSON
object on one line and gets one line back. `prepare`, `key` and `grant` are orders, taken only from
the controller's unit. The controller's own interface, to the core, is in
`docs/station-controller.md`.

- `{"cmd":"prepare","kind":"air"|"bench"|"first","wav":"/abs/BURST.wav","service":"S","channel":"LABEL","control":"automatic"|"local","final":false}`
  answers `{"ok","exit","reason","token","expires_s","confirm":{"kind","service","channel","control","id","ptt"}}`.
  For `bench` and `first` the confirm also carries the step's `question` and `phrase`, and
  `tone_hz` and `tone_s` when the item is a tone.
- `{"cmd":"prepare","kind":"step:dummy_load"|"step:dummy_load_clear"|"step:ptt_line"|"step:ptt_line_clear"}` and
  `{"cmd":"step","step":"dummy_load"|"dummy_load_clear"|"ptt_line"|"ptt_line_clear","token":"...","phrase":"..."}`:
  the four steps that key nothing ("The steps on the screen", below).
- `{"cmd":"steps"}`, open to the station user like `status`: each step's state (below).
- `{"cmd":"key", ...the same fields..., "wav_sha256":"<64 hex>", "claim":"C-1a2b", "id_due":false, "token":"..."}`,
  or `"standing":"MODE"` in place of the token, or, from the controller as kind `air` under
  `control: local`, neither (lean SIS, above), answers when the key ends:
  `{"ok","exit","reason","keyed","keyed_s","id_sent","unkey","sha256"}`, and `played_end` on a key that
  played its burst in full: the wall clock (Unix seconds) just before the player started, plus the burst's
  length, so never later than the audio's end. The station controller hands it to ale-link as an ALE
  frame's end (`docs/ale-link.md`, "The reply's start"). `claim` is required.
  `wav_sha256` is required on every key but a step's key of a tone (a `bench` or `first` key, which
  carries its token and `confirm`, the typed answer); the reply's `sha256` is that of the bytes
  gale-key read.
  A `first` key's reply also carries `marker`: `{"name":"ON_AIR_ENABLED","written"}` when the
  approver wrote it, or `null` with `marker_why`.
  The controller may supply `id_due`. The service table determines whether gale-key appends an ID.
  Fields gale-key does not read, such as `to`, are
  ignored.
- `{"cmd":"prepare","kind":"standing:MODE","service":"S"}`, `{"cmd":"grant","mode","service","token"}`
  and `{"cmd":"revoke","mode"[,"service"]}`: the standing grants above.
- `{"cmd":"status"}` says whether the station is ready and, if not, why. It never includes a call
  or a frequency. It shows the three interlocks without a prepare,
  `"interlock": {"dummy_load": {"ok","why"}, "ptt_line": {"ok","why"}, "on_air": {"ok","why"}}`,
  each from the very check a key makes. It also gives `services` (per service: `transmit`,
  `id_call_set`, `listen_only`, `used`, `id_last_s_ago`), `grants`, `controller_unit`,
  `controller_cgroup` (`resolved` or `unresolved`), `tables_refused` and `retired_host_keys`.
- `{"cmd":"unkey"}` clears both lines.

The exit codes are those of the command line below. One key runs at a time. The unkey socket,
`/run/gale-key/unkey.sock`, is answered even while a key runs, and cuts it.

## The steps on the screen (Physical, with Network management)

Alex's ruling, 2026-11-29 (ROADMAP section 7 stage 3, item 3): the bench, confirm-dummy-load,
confirm-PTT and first on-air steps go on the kiosk's screen in place of the root CLI steps, and
they are attested by an agent, by walk. He chose "An agent, by walk" over "You, at the kiosk" and
"Keep them as root steps"; those are a Tyr's option labels. `PTT_CONFIRMED` and the first on-air
record then say that an agent saw it, not a person. The dummy-load interlock's renewal is one of
these steps (ROADMAP, Later, "Carried out of stage 2", item 10).

Alex's ruling, 2026-12-04: the onboarding and characterization steps "stay out of the operator
appliance. They become a separate tool called the engineering kiosk", which is choices of
`scripts/test-menu.sh`. For the STEPS screen he chose the option "Move bench and PTT only". So the operator kiosk's
STEPS screen shows three rows: DUMMY LOAD (`dummy_load`), FIRST ON AIR (`first_on_air`) and ALE
ANSWER (`ale_answer`). The bench and PTT line steps are made in the engineering kiosk, test-menu
choice e12 (`tools/bench_steps.py`), through the core's `step_prepare` and `step_confirm` as the
screen made them, the script giving the y and the typed answer itself, recorded as agent-attested.
The core, the station controller and gale-key keep all five steps, and `steps` reports them all:
when the bench or PTT line step is next or not done, the STEPS screen's summary line names it,
"made in Station Setup" (since 2026-12-30; before that "made in the engineering kiosk").

Alex's ruling, 2026-12-30: the bench key and the PTT line step are ALSO in Station Setup, where the tester looks at
the radio's TX light and confirms it (choice "Test the transmitter into the dummy load", `scripts/station_setup.py`,
`docs/guided-setup.md`). The 2026-12-04 ruling stays for the rest: the operator kiosk's STEPS screen does not get
these steps, and the engineering kiosk keeps e12. The approver still writes `attested = agent` for a step made there:
it has no form for a person.

The layers: the kiosk shows each step and takes the act (Application); the core passes it on and
holds nothing of it (Network management); the station controller claims and tunes the radio for a
step that keys (Data link, set in Physical); gale-key runs the gates and keys (Physical); the root
approver writes the markers (Network management, the root-held approvals).

### Who attests, and how

- **An agent, by walk.** The agent walking the kiosk's web terminal makes each step's act and
  types its answer, as it walks every other screen (`docs/agent-walk-plan.md`: the walk is live,
  with no other harness, and the agent presses the y). The approver writes `attested = agent`
  into the marker.
- **What the agent sees is the station's own report**: gale-key's account of the bench key (PTT
  asserted on the line in use, the tone played whole, PTT off sent, both lines read low after), and
  the controller's report of the radio under the step's claim. `tools/bench_steps.py` answers the
  PTT line step on that report as `steps` gives it: the bench row done, ended `keyed` with PTT off
  `sent`, on the PTT line in use. It is not a look at
  the radio's TX lamp or at the coax.
- **The dummy load and the antenna are Alex's hands** (ROADMAP section 7 stage 3, item 3: bench
  work needs the FT-897D back on the dummy load). The answer `DUMMY LOAD` is the agent's word that
  the radio feeds the dummy load, and an agent cannot see where the antenna output goes. So it
  gives that answer on Alex's word, in its session, that the radio is on the dummy load, and the
  answer `ON AIR` on his word that it is on a dummy load or on its antenna. On an antenna, the
  operator is responsible for a free channel that he is permitted to use.

### One act per step

| step | the question on the screen | typed answer | keys | needs | writes |
|---|---|---|---|---|---|
| `dummy_load` | The radio's antenna output goes to a dummy load, now. | `DUMMY LOAD` | nothing | the antenna setup can be read | `DUMMY_LOAD_CONFIRMED`, with the antenna setup's hash |
| `dummy_load_clear` | Clear the dummy-load confirmation: nothing keys into the dummy load until it is confirmed again. | `CLEAR` | nothing | a `DUMMY_LOAD_CONFIRMED` file, holding or not | removes `DUMMY_LOAD_CONFIRMED` |
| `bench` | This keys the radio into the dummy load: a 1000 Hz tone for 5 s on LABEL (S), PTT rts. | `y` | the dummy load | `DUMMY_LOAD_CONFIRMED` | the key log only |
| `ptt_line` | On the bench key at TIME (rts), the radio went to transmit and back. | `IT KEYED` | nothing | a bench key on the line in use, within the hour, that ended with PTT off sent | `PTT_CONFIRMED` |
| `ptt_line_clear` | Clear the PTT line step: nothing is sent on a PTT line until the step is made again. | `CLEAR` | nothing | nothing: also taken when no step is recorded | removes `PTT_CONFIRMED` |
| `first_on_air` | This keys the radio ON AIR on LABEL (S), PTT rts, the first time on this station. | `ON AIR` | on air | `PTT_CONFIRMED`, and no `ON_AIR_ENABLED` yet | `ON_AIR_ENABLED`, when the key ends with PTT off sent |

`dummy_load`, `dummy_load_clear` and `first_on_air` are made on the operator kiosk's STEPS screen;
`bench` and `ptt_line` in the engineering kiosk (test-menu choice e12) or in Station Setup's transmit test. The
questions above are the controller's either way.

- **Two requests per step.** A prepare runs every gate the step has and answers a one-shot token,
  with the question and the answer it wants. The act carries the token and the typed answer. The
  token rules are the operator's y's (above): spent on first use, made or refused; at most 120 s
  old; not under 0.5 s after the prepare; and bound to the step. A `bench` or `first` token is
  bound to the item, service, channel, dial, mode, PTT method, kind, control and final mark, as a
  key's is. A `ptt_line` token is bound to the PTT method and the bench key it confirms. A wrong
  answer refuses and spends the token, and nothing is written or keyed.
- **A step's key is a key.** It passes every gate: the PTT port, the keying file, EMCON off, the
  service's table, the ID call, the
  channel and the radio check just before PTT on. EMCON on keys nothing. PTT stays the hardware
  line on the controller's order, never VOX and never CAT, and nothing here writes 0xBE.
- **The tone** is 1000 Hz for 5 s at -10 dBFS, as install step 6 always keyed it. The controller
  chooses it, and the kiosk does not offer another.
- **The interlock holds until it is cleared or the antenna setup changes** ("The dummy-load
  interlock", above), never by time. Confirming it again is the dummy-load step again; clearing it
  is the clear step. `steps` says when it was confirmed and how old it is.
- **The clear step reaches the kiosk through the core**, which passes `dummy_load_clear` on as it
  does `dummy_load` (core `docs/api.md`, "Steps", phoenix_nest_mars#7). Its act answers
  `{"ok":true,"exit":0,"step":"dummy_load_clear"}`, with no `marker`. The kiosk's STEPS screen
  has no action for it yet.
- **The clear step of the PTT line**, `ptt_line_clear`, takes back the PTT line step, for both
  lines. It only takes a permission away. An on-air key, the first on-air key and a standing grant
  need `PTT_CONFIRMED`, so each is refused until the PTT line step is made again, also after a
  restart. gale-key also drops the standing grants it holds, also when the approver then fails.
  It does not change the key log, so a bench key that ended cleanly within the hour can still
  answer a new PTT line step, and it keeps `ON_AIR_ENABLED`, the record that the first on-air key
  was made. Station Setup's transmit test makes it when the answer to its TX light question is not
  Y; `tools/bench_steps.py ptt-line-clear` makes it from the engineering side. Its act answers
  `{"ok":true,"exit":0,"step":"ptt_line_clear"}`, with no `marker`.

### On a radio head (the 857Draws unit)

A station whose radio is a radio head has no gale-key: the Pi keys the radio on its DRAWS line,
through draws-send. There the station controller makes the dummy-load step in gale-key's place,
with gale-key's question, answer, token rules, attestation (`attested = agent`, `by = kiosk step`)
and rule: it holds until it is cleared (the clear step) or the antenna setup changes, never by time.
The Pi's own check (core repository, `stations/draws-pi/bin/draws-txwav`) reads no clock either
since phoenix_nest_mars#6; it needs `date` and `written` well formed and on one day. The interlock
it writes is the Pi's own tx-enabled file, written as root with `sudo -n` over the unit's ssh, and
it is the unit's transmit gate: every key on the unit needs it, a send from COMPOSE included,
because the unit is tested on the dummy load only (Alex, 2026-11-28). The bench, confirm-PTT and
first on-air steps do not apply there: the first on-air row (and the ALE ANSWER row, where the unit
cannot answer in time) says why, and `tools/bench_steps.py` refuses the bench step there. `docs/station-controller.md`, "A
radio head: the 857Draws unit" and "Local requests: the steps", has the detail.

### Who may start a step

A step goes down one chain, kiosk, core, controller, gale-key, approver, and each takes it only
from the one before:

- gale-key takes a step's `prepare`, `step`, and a `bench` or `first` key only from the
  controller's unit (the order check under "Under the station controller"). No root peer, no CLI.
- The controller takes `step_prepare`, `step` and `step_cancel` only from the core's unit, by the
  same peer check it makes on its SIS sockets (`docs/station-controller.md`, "Local requests: the
  steps").
- The core sends them only for an operator's act on the kiosk's step screen (core `docs/api.md`,
  "Steps"). No program starts a step by itself: no schedule, no automatic mode, no standing grant.
  Named programs take a step through the core's API, as the kiosk does (`step_prepare`, then
  `step_confirm` with the typed answer and confirm `Y`), each run by hand, once:
  - `deploy_station.sh --fresh` takes DUMMY LOAD (and ALE ANSWER, only when the core is not in EMCON), on Alex's word of 2026-11-30
    (`tools/fresh_station.py`; `docs/deploy-station.md`).
  - `tools/ldg_tune_walk.py` takes one `bench` step for the amateur service, and tunes the LDG
    tuner on its carrier. Alex approved the design on 2026-12-03 (`docs/ldg-tuner.md`, "The tune
    walk"). It needs DUMMY LOAD confirmed, and its key passes every gate a bench key passes.
  - `tools/bench_steps.py` takes the `bench` step, then the `ptt_line` step: the engineering
    kiosk's choice e12 (`scripts/test-menu.sh`), since the two left the operator kiosk (Alex,
    2026-12-04). Station Setup's transmit test takes the same two through the same functions, the person's Y before
    the key and the person's word on the TX light before `ptt_line` (Alex, 2026-12-30). The engineering kiosk's keyed measurements (choices e7 to e11, e13 and e14) take no
    step: they key through `tools/eng_gates.py` under the engineering take-over
    (`tools/eng_direct.py`).
- The approver takes requests only from gale-key's unit.

### e18: RSP leakage into the radio's receive audio

The engineering kiosk's choice e18 (Alex, 2026-12-26) shows if the RSP puts a signal into the receive audio of the
FT radio. It only receives. It never keys. Start it with `scripts/test-menu.sh e18 gangleri` or `e18 har`.

For each automatic-control channel of the station's scan plan, e18 does these steps:

1. It tunes the radio to the channel and reads the dial back.
2. It reads 5 s of receive audio with the RSP off (the scanner stopped).
3. It starts `build/ale-scan` with the station's scan plan and SDR input, and holds the window of the channel. It reads
   5 s of receive audio with the RSP on. Then it stops the scanner.
4. It reads 5 s of receive audio with the RSP off again.

For each reading it shows the level and the strongest steady tone from 300 Hz to 2700 Hz (dB above the median of that
band). It then shows the difference that the RSP makes. The two "off" readings must agree, within 3 dB of level and
6 dB of the tone. If they do not, the channel is "not decided". There is no pass limit: the owner decides the limit.

The exit status is 0 when all channels are measured. It is 1 when a channel is not measured: no audio, digital
silence, a wrong dial read back, or an RSP that did not start. It is 2 when nothing can be measured, for example on a
station with no RSP. No audio is written or sent. The output names channels by their labels only. At the end e18 sets
the dial back.

### The approver

`gale-key --approver`, run as `gale-key-approver.service` (`User=root`, `Group=gale-ptt`). It is the
one root process, and it writes the three markers and nothing else, with a line in the key log for
each (`by: gale-key-approver`). It opens no port, plays nothing and asks nothing of the controller
or the core.

- **Its socket** is `approver-socket` in the host file, default
  `/run/gale-key-approver/approve.sock`, mode 0660, `root:gale-ptt`, in the unit's runtime
  directory (0750). Only gale-key's service has the group.
- **Its peer** must run in gale-key's unit, `keyer-unit` in the host file (default
  `gale-key.service`): the peer's `0::` control group, whole, is the one systemd names for that
  unit, asked on each request. Anything else is refused.
- **One request**, `{"cmd":"approve","step":"dummy_load"|"dummy_load_clear"|"ptt_line"|"ptt_line_clear"|"on_air"}`,
  answered `{"ok":true,"marker":{"name","written"}}` or `{"ok":false,"reason"}`. `dummy_load_clear`
  removes `DUMMY_LOAD_CONFIRMED` and answers `{"ok":true,"cleared":{"name","at","was"}}`, `was`
  false when there was no file. `ptt_line_clear` removes `PTT_CONFIRMED` and answers the same way.
- **It checks the files itself** before it writes, never the request's word: for `ptt_line`, the
  key log's last bench key by the service is on the keying file's PTT method, within the hour, and
  ended with PTT off sent (the check the root step made); for `on_air`, there is no
  `ON_AIR_ENABLED` yet, `PTT_CONFIRMED` holds for the method in use, and the key log's last key by
  the service is a `first` key that ended with PTT off sent within the last 5 minutes. For
  `dummy_load` the step's typed answer is the attestation; the approver reads the radio table and
  the channel table of record itself, writes the antenna setup's hash into the marker, and refuses
  when it cannot be read.
- gale-key asks it for `dummy_load`, `dummy_load_clear`, `ptt_line` and `ptt_line_clear` when the
  step's act passes, and for `on_air`
  when a `first` key ends with PTT off sent. An approver that does not answer writes nothing, and
  the step says so.

### The state reported up

`{"cmd":"steps"}` (open to the station user, as `status`) answers what the screen shows. It names
no call and no frequency:

```json
{"ok": true, "ptt": "rts",
 "dummy_load": {"ok": true, "why": "", "written": "2026-11-29T15:00:00Z", "age_s": 600, "left_s": null,
                "attested": "agent"},
 "bench": {"ok": true, "why": "", "at": "2026-11-29T15:02:00Z", "age_s": 480, "ptt": "rts",
           "service": "S", "channel": "LABEL", "result": "keyed", "keyed_s": 5.4, "unkey": "sent"},
 "ptt_line": {"ok": false, "why": "...", "written": null, "ptt": null, "attested": null},
 "first_on_air": {"ok": false, "why": "...", "written": null, "attested": null},
 "next": "ptt_line"}
```

- `dummy_load.ok` and `why` are the very check a bench key makes; `age_s` is from the marker's
  `written`, null with no marker. `left_s` is always null: the confirmation holds until it is
  cleared or the antenna setup changes. It stays in the reply so an older reader shows no time.
- `bench` is the key log's last bench key, `result` `keyed` (ended clean, PTT off sent) or `cut`; `ok` is true when it is one `ptt_line` may confirm now, and `why` says why not.
- `ptt_line.ok` and `first_on_air.ok` are the checks an on-air key makes.
- `attested` is `agent` for a marker the approver wrote, `root` for one an older root CLI step
  wrote, null with none.
- `next`, before the first on-air key is recorded (`first_on_air.ok` false), is the first step not
  done, in the order of the table above. A later step holding skips nothing: a cleared or voided
  interlock, or a bench over an hour old, is next again after `PTT_CONFIRMED` is written.
- **On air** (`first_on_air.ok` true, the coordinator's ruling, 2026-11-29): the dummy-load and
  bench steps are needed only for bench work, since an air key
  needs neither. So `next` skips them: it is null while
  `ptt_line.ok` holds. When the PTT line is no longer confirmed (another line was set in the
  kiosk), confirming it again is bench work, and `next` is the first step not done in table order,
  as before the first on-air key.
- The kiosk labels the dummy-load row "for bench work only" when it is not done and the station is
  on air, and its summary line says the station is on air and names a bench step not done as "for
  bench work only" too (the bench step is not a row of the operator kiosk).

## Command line

```
gale-key --status
gale-key --steps          (each step's state, as the kiosk shows it)
gale-key --wav B.wav --service S --channel LABEL --claim C [--control local] [--final] [--id-due]
gale-key --grant MODE --service S | --revoke MODE|all [--service S]
gale-key --unkey          (the service, a key in progress too; with no service, nothing to send)
gale-key --approver       (the root approver, gale-key-approver.service)
```

The key and grant commands send orders, so the service refuses them unless they run in the
controller's unit. `--bench`, `--confirm-dummy-load`, `--confirm-ptt-line` and `--first-on-air`
are retired: the steps are made through the core, on the operator kiosk's screen or in the engineering kiosk ("The steps on the screen", above). Each is
refused, exit 2, naming where the step is made now, and nothing is asked of the service.

| exit | meaning |
|---|---|
| 0 | done |
| 1 | failed before keying |
| 2 | refused |
| 3 | an interlock or marker refused it |
| 4 | keyed, then cut, PTT off sent |
| 5 | PTT OFF COULD NOT BE SENT: switch the radio off |
| 6 | the service did not answer |

## Install procedure

The dummy-load bench is the step that confirms the PTT line before the radio goes on air.

1. On Gangleri, as the station user, run the installer (command below). It first checks for
   python3-serial (pyserial), python3-numpy and python3-scipy. If one is missing it refuses and
   prints the `sudo apt-get install --no-upgrade ...` line as a root step; it never installs a
   package. `--audio-group` is required: the group that has the CODEC, `scu17-audio` on the
   station (gale-rx's group). The service gets `gale-ptt`, `dialout` and that group as
   supplementary groups, from its unit; the station user is in none of them because of gale-key,
   and the installer refuses when anyone is in `gale-ptt`, as a member or by primary group. The
   command:
   `scripts/install_gale_key.sh --ptt-line rts|dtr --audio-card CODEC --audio-group scu17-audio --scu17-serial SERIAL [--outbox DIR] [--cat-ptt on]`.
   `--scu17-serial` is required: `SERIAL` is the SCU-17's CP2105 serial (`ID_SERIAL_SHORT`). It is
   the station's own and is written nowhere in this repo.
   `--channel-plan` and the other `--*-plan` options are retired (ignored, with a NOTE), and with
   `--cat-ptt on` the service refuses to start.
   It installs gale-key with `cat_guard.py`, `radio_mode.py`, `gale_msg.py` and `services.py` (the
   service tables' loader) beside it. The host file's `outbox` is the station controller's spool,
   `/var/lib/gale-rx/outbox` (`docs/station-controller.md`, "The burst"), unless `--outbox` names
   another directory. The path is written in one spelling (no slash at its end). The installer
   makes the spool: the station user's, 0700, because gale-rx and gale-key both run as that
   user. A reinstall that changes the outbox an installed host file names says so (`NOTE the
   outbox CHANGES`): a rerun with no `--outbox` moves an older station's outbox to the spool at
   gale-key's next start, and a core from before the controller's link then cannot send. It
   also installs the state directory
   `/var/lib/gale-key` (root:gale-ptt 3770), both udev rules, the host file and the unit (restart
   always, backing off from 2 s to 60 s, never giving up), and enables the unit (gale-rx's system unit is enabled by
   `install_rx_root_gangleri.sh`; at boot gale-key starts after it). It does not start
   it, it never runs `udevadm trigger`, and it writes no marker. It also installs and enables
   `gale-key-approver.service`, the root approver (`User=root`, `Group=gale-ptt`, ordered
   `After=gale-key.service`), which it does not start either.
   `scripts/test_install_gale_key.sh` tests it against a fake root.
2. Connect the radio to a dummy load. Set switch S1001 in the SCU-17 to the PTT line chosen in
   the kiosk (the keying file's `ptt_line`).
3. Unplug and replug the SCU-17's USB cable, or reboot. The ports appear as `/dev/scu17-cat` and
   `/dev/scu17-ptt` and the service starts. `gale-key --status` should show `ptt_port: held` with
   both lines low.
4. Set the station's call in the kiosk: until a call is set, nothing keys. Make the dummy-load step
   on the kiosk ("The steps on the screen", above). It holds until it is cleared or the antenna
   setup changes ("The dummy-load interlock", above).
5. Watch the radio's TX indicator through step 3, a reboot and another replug. It must not light.
   This checks the window before the service holds the port.
6. Make the bench step in the engineering kiosk (test-menu choice e12). The radio keys into the dummy load for about 5 s on the line
   in use, under a claim the controller takes for the step, then unkeys. Then make the confirm-PTT
   step. Check the kill switch on the PTT line, if one is fitted: with it open, the bench key must
   not key the radio. The radio's DIG MODE menu is the operator's panel setting, USER-U: all
   digital traffic is upper sideband. If the line changes, bench and confirm again before the next
   on-air key.
7. **The first on-air key** is the first on-air step on the kiosk, attested by an agent (Alex,
   2026-11-29). When its key ends with PTT off sent, the approver writes `ON_AIR_ENABLED`. Until
   that marker is there, nothing keys on air. No installer and not the service creates it, on any
   host.

### What the test of the installation does not see

`tests/test_setup_never_keys.py` counts each key order in the installation, the setup and the
recovery: a PTT line that goes high on a fake port, an open of the PTT port by an installer, a CAT
transmit command, a `key` order to gale-key, a request from the message core to the station
controller and a `draws-send`. The count is zero in each case. It is one for each control.

The test does not see what the kernel does to RTS and DTR inside `open(2)` on a real port ("PTT",
above). A pty and the fake port cannot show it, so the test is no proof that no line goes high at
that moment. The fake port only models it: it records a raise at the first open and none at a
restart, because the port keeps B0. gale-key opens the port when it starts, and these start it or
let it start:

- `tools/radio_install.py` without `--no-keying-start` enables `gale-key`, and its port rule
  starts it at a plug-in.
- `scripts/install_gale_key.sh` does the same.
- `scripts/install.sh --fresh` restarts a `gale-key` that ran before the run.
- `scripts/guided_setup.py` starts it in the choice "Make the station ready to transmit", after the dummy load question
  and a `Y` (`docs/guided-setup.md`). It makes sure first that radio silence (EMCON) is on, and the operator turns it off.

With one of these, have the radio off or on a dummy load. The test runs no `install.sh` on a real
computer: it runs the radio step on a fake root, and the radio side's and the fresh run's own shell
functions with a stand-in `systemctl`. It does not see a radio that keys by itself (VOX, a footswitch
or its own panel).


## 110B Appendix C

```sh
gale-tx --waveform 110b-appc --mode C3200L --in payload.bin --out burst.wav
```

Prefix the modem's mode with `C`. For 3200, 4800, 6400, 8000 and 9600 bit/s the
suffixes are `US`, `VS`, `S`, `M`, `L` and `VL` (ultra short through very
long). `C12800US` is the only 12800 bit/s mode. On the gale-tx command line,
`U` is shorthand for `US`, so `C12800U` renders the same burst as `C12800US`.
Service tables and live receive use the modem's `US` spelling.

The installer supplies `appc_tx` with the other modem programs. `GALE_APPC_TX`
overrides the default `~/.local/lib/greybeard-ale/rx-sched/bin/appc_tx`.
The backend writes the Appendix C EOM and interleaver fill. gale-tx applies the
same carrier, 8 kHz PCM, level and padding contract as for the other waveforms.

The transmitter uses variant 0. The T8 runner decoded two recordings from another
transmitter, 3200L and 3200VL, with the receiver's default variant 0, clean with
EOM in both. The scrambler measurement and FEC evidence are in the modem's
[SPEC-NOTES](../third_party/m110b-appc/docs/SPEC-NOTES.md). T8 is receive interop
evidence for those two modes, with unknown original payloads. The 31-mode test
with our appc_tx and appc_rx verifies exact bytes in local loopback. Transmit
interop with another modem remains untested.
