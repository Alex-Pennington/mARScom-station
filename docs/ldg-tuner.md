# LDG AT-200PC tuner: driver, daemon and socket contract

`tools/ldg_tuner.py` drives an LDG AT-200PC automatic antenna tuner. It sits between munin's
FT-897D and the antenna, on its own serial port. It runs as a small daemon on munin. A JSON-lines
control socket offers ten commands and one status block. `tools/ldg_tuner_sim.py` is a
simulator of the tuner, and `tests/test_ldg_tuner.py` tests the one against the other.

Section 5 is the **socket contract**. It is written so that a separate team can implement the
client side without asking: the owner of appliance-core (phoenix_nest_mars, `src/appliance-core`,
the core on port 4100) forwards its tuner commands to this socket. gale-term's screen is built
against the simulator behind the same socket.

Every point the manual leaves open is marked **UNVERIFIED** here and in the code, and is
listed in section 9. None of them is assumed to be true of the real unit.

Phase P0 (this document, the driver, the simulator, the tests) touches no hardware: no serial
port is opened on any host.

## 1. Where it sits

```
  FT-897D ── coax ── AT-200PC ── coax ── antenna
     │                  │ DB-9 (TX, RX, RTS, CTS)
  SCU-17 (CAT)       USB-serial adapter
     │                  │
  gale-rx / gale-key  ldg-tuner daemon ── control socket ── appliance-core (forwards) ── gale-term
```

The tuner's port and the radio's CAT port are separate devices. The daemon never opens the
SCU-17. It reads whether the radio is keyed from `/proc` (section 4).

### Antenna ports on Gangleri (Alex, 2026-12-03)

- **ANT1 is the dummy load.**
- **ANT2 is the on-air antenna.** It runs to an MFJ-1708SDR T/R switch, then to the antenna and
  the SDR. The 1708SDR is in service: its PTT line is wired to the FT-897D's TX-GND (Alex,
  2026-12-03), so on PTT it grounds the SDR's input.
- **Tunes run on ANT1, with everything connected** (Alex, 2026-12-03). Nothing is unplugged for
  a tune: the carrier goes into the dummy load, and the 1708SDR protects the SDR on PTT.
- **Power.** The FT-897D's panel power is 20 W. Output power is the only power setting on the
  radio, and no CAT command sets it. ALC is read only, through the undocumented CAT set. So
  nothing here checks or sets power by CAT. A tune's power is checked by the tuner's own forward
  reading (60) during the carrier (`tools/ldg_tune_walk.py`, below).

`tools/ldg_tuner_walk.py` selects ANT1 (10) in its step 2, under rule 2, and passes only when the
tuner answers with an antenna reply (4) saying port 1, which is parameter 0 [1, p. 17]. With no
such reply, a reply of 1 (port 2), or any other value (malformed), the step fails and the walk
stops before bypass. The walk never sends ant2 (11): it is not in
`WALK_OPS`, and `tests/test_ldg_tuner_walk.py` (class `CommandSet`) fails if it is added.
Whether the tuner answers a set at all is question 8 (section 9): a tuner that does not answer
ant1 fails the walk's step 2.

The walk writes a raw log of every byte it sends and receives in steps 2 to 4: hex, with the
milliseconds from the last wake (RTS rising edge) to the write or read. It goes to `--raw-log
FILE`, or by default to `ldg-tuner-walk-raw-<UTC>.log` beside the configuration's `log`. Bytes the
driver would drop at an input reset are read and logged first, marked `drop`. Every FAIL line in
steps 2 to 4 ends with that step's received bytes in hex. The two parameters of a frequency reply
(7) are masked as `xx` in both.

### The tune walk (`tools/ldg_tune_walk.py`)

The P2 tune: one full tune (6) into the dummy load, on the bench step's carrier. Alex approved
the design on 2026-12-03. It is one command. Its first keyed run on a station is the
coordinator's, after Alex has seen it. Its output is the read-only walk's:
`PASS|FAIL|SKIP <step> <what>: <detail>`.

**Two parts.** Alex, 2026-12-03: "The tuner should be a primitive", because other tuners will come.

- **The station's part** knows no tuner: `tools/ldg_tune_walk.py`. It holds the preconditions,
  the TX gate, the carrier, the abort order, the logs and the exit codes. It drives the tuner
  only through `TuneTarget`, a small interface:
  - select a port and confirm it;
  - bypass;
  - a full tune, ok or failed with a reason;
  - read forward, reflected and SWR;
  - an idle check.
- **The LDG part** is `tools/ldg_tune_target.py`, which fills that interface. It reuses the
  read-only walk's preflight, `WalkLine` (as `TuneWalkLine`, with its own allow-list) and raw
  log.

**Preconditions.** Each one fails closed with exit 2, before anything keys:

1. **The tuner's port**, as the read-only walk checks it.
2. **The dummy load:** the core's `steps` reads `dummy_load.ok` true.
3. **gale-key:** its `status` reads `"keyed": false`, `ok` true, the PTT port held, EMCON off,
   and neither PTT line high.
4. **ANT1:** 59, 64, then 10 under rule 2. The tuner must answer with reply 4, p1 = 0 (port 1).
   Then 40 (the settings read), where every antenna reply must also say port 1. Then 57.
5. **Idle:** 60 and 61 both read below 1.00 W.
6. **The amateur service's channel:** the core's `step_prepare` of `bench` for the service
   `amateur`. Its reply must name the bench step (`confirm.kind` `bench`, or `step` with
   `confirm.step` `bench`), the service `amateur`, and the tone, 1000 Hz for 5 s. Any other
   reply is followed by `step_cancel`.

Two things are not preconditions. **No CAT power check** (Alex's ruling 1, 2026-12-03): the
walk reads no transmit meter and asks gale-rx and the radio drivers nothing. Power is checked
only by the tuner's forward reading during the carrier.

**The transmit gate** (Alex's ruling 2, 2026-12-03; rule 3 below). `open_tx_gate` is the one
function that opens a `TxGate` on hardware. It opens it only after the prepare above has passed
and the core's `steps` still reads the dummy load as confirmed.

**The carrier is the bench step's own.** After the 0.5 s arming time, a worker thread sends the
core's `step_confirm` with the answer `y`, as `tools/fresh_station.py` sends a step. The
controller then orders gale-key's key: 1000 Hz for 5 s, at -10 dBFS (`docs/gale-tx.md`, "One
act per step"). The walk keys nothing itself. To cut the key, it sends `{"cmd":"unkey"}` on
`/run/gale-key/unkey.sock`.

**The sequence:**

1. **The carrier.** Poll 60 and 61 about every 0.12 s. The carrier counts as up on two
   consecutive forward reads of 5.00 W or more (`MIN_TUNE_W`), within 3 s of the confirm. Every
   read must be 25.00 W or less. In bypass, with the carrier up, the SWR from forward and
   reflected power must be 1.5 or less.
2. **The tune.** Send full tune (6) through `Tuner.tune("full", bypass_on_fail=False)`.
3. **The reply.** Wait for reply 9 or 10 for min(6.0 s, tone end - 0.3 s). The tone's end is
   counted from the last forward read below 5 W, the earliest the carrier can have started, plus
   the prepare's `tone_s`. Reply 10's p1 is the reason: 0 no RF, 1 RF lost, 2 over the
   threshold.
4. **After a 9.** With 0.6 s or more of carrier left, read 60, 61 and 62, then 40. The SWR comes
   from the 62 reply by the manual's formula (section 2). With less carrier left, this step is
   skipped (SKIP).
5. **After the tone**, all of these must hold: the step's reply has exit 0 and `unkey` `sent`,
   gale-key reads `"keyed": false`, and 60 reads below 1 W.
6. **Bypass.** 57, under rule 2. Nothing is stored: 46 is never sent.

**Abort.** PTT drops first, always.

- **Triggers:** forward above 25 W; no carrier (under 5 W) within 3 s, in which case 6 is
  never sent; SWR above 1.5; no reply to the tune; reply 10; a gale-key fault (the step's reply
  arrives early or not ok); the 60 s cap on the whole keyed phase; any exception; SIGTERM,
  SIGINT or SIGHUP. A `finally` runs the same path.
- **The path:** the unkey, then up to 3 s waiting for gale-key to read `"keyed": false` and for
  60 to read below 1 W, then 57 under rule 2.
- **When PTT-off is not confirmed:** if RF does not drop, if it cannot be read, or if gale-key
  reports exit 5, 57 is not sent. The walk prints
  `FAIL ... PTT OFF COULD NOT BE CONFIRMED: switch the radio off` and exits 5.

**What it may send.** `TUNE_WALK_OPS` holds the read-only walk's set, plus full tune (6) and the
settings read (40). It never sends 5, 11, 58, 63, 46, 65, 66, 67, 44 or 45, and it sends no
key or PTT frame to the tuner. Opcode 6 leaves `_send` only through `Tuner.tune`.

**Exit codes:** 0 pass; 1 failed, with PTT-off confirmed; 2 refused before keying; 5 PTT-off
not confirmed.

**Logs.**

- **The raw byte log**, as the read-only walk writes it, with frequency replies masked.
- **One JSON line** (`event` `tune_walk`) in the configuration's `log`. It carries:
  - the tune kind and the reason, and `tune_ms`;
  - when the carrier was detected;
  - the meters idle, in bypass under the carrier, after the tune, and at the end;
  - the step reply's `exit`, `keyed_s` and `unkey`;
  - whether the walk cut the key, and the bypass outcome;
  - the UTC time.

  It never carries a frequency, a call, a serial or a port path.

`tests/test_ldg_tune_walk.py` runs every case off air, in one script. It drives fakes of the
core's step port and gale-key's status and unkey sockets, with the simulator's carrier timeline.

The driver itself can still select ANT2: `tuner_antenna` with port 2, `tuner_channel`,
`tuner_pre_tx` and `tuner_post_tx` for a channel whose `ant_rx` or `ant_tx` is 2, and
`tuner_recall`'s memories-table fallback for an entry on port 2 (rule 7, section 5).

### The RF path protocol (`tools/ldg_tuner_protocol.py`)

One command, which proves where Gangleri's RF goes and that the tuner behaves, before any further
keyed run through it. ANT1 is the dummy load; ANT2 is the MFJ-1708SDR and then the fan dipole. Its
exit code is the gate. Its output is `PASS|FAIL|SKIP <step> <what>: <detail>`, and a JSON-lines
record goes to `ldg-tuner-protocol-<UTC>.jsonl` beside the configuration's `log`, in
`local/tuner/`. Neither carries a frequency, a call, a serial or a port path. Channels are named
by their labels.

**Alex's rulings, 2026-12-03,** as Tyr recorded them in the brief for this protocol:

- *"ANT2 (command 11) is allowed in this protocol's receive-only step and nowhere else."* gale-key
  must read unkeyed, with keying held off, for the whole step, and the step ends on ANT1
  confirmed by the tuner's antenna reply. The tune walks keep their ban on ANT2.
- *"The keyed step runs at the radio's current 20 W panel setting."* The limit is forward power
  of 25 W or less.
- *"Choice 6 runs continue meanwhile."* Nothing in this protocol changes them.
- The RSP2 is no longer connected to the 1708SDR, so it is not in this protocol. Its readings are
  an optional leg, off by default (`--rsp2`). No RSP2 reader is wired yet, so `--rsp2` refuses.

**The S-meter** is the FT-897D's Read RX Status (E7), which gale-rx reads. The protocol asks
gale-rx's control socket `{"cmd":"rx_status"}`, a fresh E7 read on gale-rx's own loop. The
answer is `{"ok":true,"radio":...,"smeter":0-15,"squelch_open":bool,"at":"<UTC>"}`, with no
dial. The protocol never opens the SCU-17. A gale-rx without the request is refused at step 0.
The nibble is S0 to S9 for 0 to 9. Above S9 each step is 10 dB. The comparisons are in S-units
of 6 dB, so 10 counts as 9 + 10/6.

**Keying held off.** In steps 1 and 2 the protocol holds an operator claim of gale-rx's on the
FT-897D (`claim`, then `tune` to the channel), so the controller's sends wait. It reads gale-key's
status at every S-meter read, and any read that is not `"keyed": false` fails the step. Step 2
uses two claims, each under `claim-max-s`. ANT2 is selected only while a claim is held, and ANT1
is confirmed before each claim is released. When ANT1 cannot be confirmed, the claim is not
released: it lapses at its `hold_s`.

**Steps.**

0. **Preconditions, exit 2, before anything switches or keys.** Both channels (default `03DALE`
   and `14BALE`) are amateur USB channels in gale-rx's `channels` reply. gale-rx answers
   `rx_status`. The read-only walk passes. gale-key is unkeyed, holds its PTT port, reads its
   lines low and EMCON off. The core's `steps` reads DUMMY LOAD confirmed.
1. **Unkeyed baseline on ANT1.** First 59, 64, ANT1 confirmed by reply 4 with p1 = 0, then 57.
   On each channel, 60 s of S-meter, about one read a second. The ale-link floor
   (`status.ale.rx_level[].floor_db`) is recorded for frames heard in the window, or null with
   none. **A median of S3 or more is a FAIL, exit 1**, naming the channel and the reading.
2. **Receive-only A-B-A-B-A** on the first channel: ANT1, ANT2, ANT1, ANT2, ANT1.
   Alex, 2026-12-14, said “the tuner saying it switched it a pass now”. The step passes when the
   tuner's antenna reply (4) confirms every switch and the final return to ANT1. An unconfirmed
   switch fails the step (exit 1). If the final ANT1 confirmation fails, the protocol exits 5.
   Each 30 s S-meter window is recorded and reported. Neither the difference between ports nor
   the spread of the readings affects the result.

   **Old pass rule (superseded 2026-12-14).** The ANT2 medians
   average at least 2 S-units above the ANT1 medians, the ANT1 medians span 1 S-unit or less, and
   so do the ANT2 medians. Anything else is a **FAIL, exit 1**: no difference, or results that do
   not repeat. The step always ends on ANT1 confirmed, **or exits 5**.
3. **Keyed on ANT1, in bypass, with no tune.** The bench step's carrier through the core, as the
   tune walk runs it: `step_prepare` of `bench` for amateur, naming the channel, then Option A's
   gate (`ldg_tune_walk.open_tx_gate`), then `step_confirm`. The carrier is 1000 Hz for 5 s at the
   panel's 20 W. On each channel, forward, reflected and SWR (60, 61, 62) are read at about 1.5 s
   and 3.5 s after the confirm.
   - **Abort** at once on SWR above 1.5, on forward above 25 W, on a read under 5 W (no carrier),
     or on the key ending early. The unkey goes out first, then PTT off is confirmed: exit 1.
   - **Pass:** SWR 1.3 or less on both channels, the two within 0.2, and forward 25 W or less.
   - **#114 split:** then one more carrier on the first channel, with no tuner traffic at all
     while it is up.
   - No TX gate reaches the tuner (`TxGate(False)`), and 6 and 5 are never sent.
4. **#114 hang checks.** The read-only walk runs before each carrier and at once after it, within
   10 s of the key's end. A tuner that does not answer then (the walk's steps 2 to 4 fail with no
   reply) is **exit 3, "tuner hung"**, and the run stops. The record names the carrier, polled or
   unpolled, that came before the hang. A walk that reads RF with gale-key unkeyed is exit 5.

**What the tuner's line takes:** the read-only walk's commands (59, 64, 10, 57, 41, 60, 61, 62)
and 11. It takes 11 only inside step 2's switch, and refuses everything else.

**Exit codes:** 0 pass; 1 fail, with PTT off confirmed; 2 refused before keying; 3 tuner hung; 5
PTT off not confirmed, or ANT1 not confirmed after ANT2. The unkey, the return to ANT1, the
claims' release and the tuner's RTS low all run in a `finally`, and so does the clean-up after
SIGTERM, SIGINT or SIGHUP.

`tests/test_ldg_tuner_protocol.py` runs every exit path off air against the simulator, gale-key's
and the core's fakes from the tune walk's suite, and a fake of gale-rx's control socket.

## 2. The tuner protocol (the AT-200PC operating manual [1], pp. 13-18)

- DB-9, 9600 baud, 8N1, no flow control. TX, RX, RTS and CTS are wired.
- **Wake and sleep.** The tuner sleeps most of the time. An RTS pulse wakes it and it listens for
  a command; it acts on one valid command and goes back to sleep, and with no command it sleeps
  again after a while. RF also wakes it, and while RF is present it sends power, SWR and frequency
  updates [4]. So every command needs its own wake.
- **Before every command:** RTS asserted (RS-232 positive), then de-asserted, then the frame. The
  manual's minimum is 3 ms asserted and 1 ms de-asserted [1, p. 13]. `Tuner._send` holds 5 ms and
  2 ms (`RTS_HIGH_S`, `RTS_LOW_S`), as MARS-ALE 2019 does [5]: the margin covers a USB serial
  adapter's delay on each RTS edge. It uses `time.sleep` (at least the time asked). The
  simulator records each pulse, and the tests require high ≥ 5 ms and low ≥ 2 ms before the
  first byte of every command (`tests/test_ldg_tuner.py`, classes `RtsPulse` and `Wake`).
- **After every command:** `Tuner._send` waits `Timing.settle` (default 50 ms) before anything
  else goes out, so the next wake cannot arrive while the tuner is still acting on the last
  command. MARS-ALE waits 20 ms after each write [5]; 50 ms adds room for the adapter. How long
  the unit takes is **UNVERIFIED**; the simulator's `busy_s` models a tuner that misses a wake.
- **Frame:** 4 bytes, `A5 cmd p1 p2`. The preamble "is always 165 decimal ($A5 hex)"; unused
  parameters "must always be present as zeros" [1, p. 13]. Replies use the same frame, and their
  unused parameters may carry meaningless data [1, p. 13]. MARS-ALE frames the same way [5].
- **Every command and reply number is decimal.** The manual lists them so, and its own example
  sends command 67 as `0x43` [1, p. 16]. MARS-ALE 2019 defines the same decimal numbers [5], and
  so does a third control program [6]. The bench agrees: on Gangleri, 2026-12-03, 59 (auto tune
  off), sent as `0x3B`, was answered with reply type `0x11`, which is 17, auto status. Sent as hex
  (`0x59`, `0x64`, `0x60`), the same commands are numbers the tuner does not have, and got no
  reply. `OPS` and `REPLY` in `tools/ldg_tuner.py` hold the numbers, and the simulator takes them
  from there.
- **Framing, an open point.** The third program [6] writes a single command byte with no A5 and
  no parameters, with RTS still asserted during the write. The manual's 67 example also shows no
  preamble ("0x43 0x05 0x9F"). The manual's text [1, p. 13] and MARS-ALE [5] both send 4 bytes
  with A5, and the driver keeps that framing.
- Commands and replies are separate number spaces and share some numbers: ant1 and tune failed
  are both 10, ant2 and version both 11, memory tune and forward power both 05, full tune and SWR
  both 06. `OPS` is only written and `REPLY` only parsed, so nothing reads one as the other.

### Commands (host to tuner)

| No. | Meaning | Sent by ldg-tuner? |
|---|---|---|
| 41 | version | yes, at start and on request |
| 57 | relays to bypass | yes: `tuner_bypass`, and after a failed tune (rule 5) |
| 58 | auto tune on | **never** (refused by the allow-list) |
| 59 | auto tune off | yes, at every start (rule 1) |
| 5 | memory tune | only by `Tuner.tune` with the TX gate open (rule 3); never by the tune walk |
| 6 | full tune | only by `Tuner.tune` with the TX gate open (rule 3): on hardware, the tune walk's |
| 40 | update setting data: the tuner sends the state of all its tuning relays [1, p. 14] | a read, by the tune walk (`Tuner.settings`); not a relay command |
| 46 | store | `tuner_store` |
| 52 | SWR threshold 1.5 | **never** (not in the API) |
| 60 / 61 / 62 | read forward / reflected / SWR | polled (rule 6); 60 also before every relay command (rule 2) and before every tune (rule 3) |
| 63 | live updates on | **never** (rule 6) |
| 64 | live updates off | yes, at every start (rule 6) |
| 65 | set L, p1 = 0-127 | `tuner_set`, recall |
| 66 | set C, p1 = 0-127 | `tuner_set`, recall |
| 8 / 9 | Hi Z / Lo Z | `tuner_set`, recall |
| 10 / 11 | antenna 1 / 2 | `tuner_antenna`, `tuner_channel`, `tuner_pre_tx`, `tuner_post_tx` (rule 7) |
| 67 | settings for frequency: p1 p2 = period MSB, LSB; period = 20480 / MHz | recall (rule 4) |
| 44 / 45 | standby / active | **never** (not in the API) |

The allow-list (`ALLOWED`) also fixes the parameters. A command with no parameters must send
`0 0`. 65 and 66 take p1 0-127 and p2 0. 67 takes a nonzero 16-bit period. `check_command`
refuses anything else, and `Tuner._send` is the only code that writes to the line
(`tools/ldg_tuner.py`, `Tuner._send`, "THE ONLY WRITE").

Relay commands are 57, 65, 66, 8, 9, 10, 11 and 67. 67 is in that set because whether it
switches relays itself is UNVERIFIED. Rule 2 applies to each of them, and the keyed check runs
inside `_send`, immediately before the frame goes out.

### Replies (tuner to host)

Every response code the manual lists [1, pp. 17-18], in decimal:

| No. | Meaning | Parsed as |
|---|---|---|
| 0 | no operation; "also sent to indicate AT200PC has woken up" | never an answer to a command: dropped, not counted |
| 1 | L | p1 0-127 |
| 2 | C | p1 0-127 |
| 3 | HiLo | p1 0 or 1; **UNVERIFIED:** 1 = Hi Z |
| 4 | antenna | p1 0 = port 1, 1 = port 2 [1, p. 17]; anything else is malformed |
| 5 | forward power | 16-bit, centi-watts; **UNVERIFIED:** MSB first |
| 18 | reflected power | 16-bit, centi-watts; **UNVERIFIED:** MSB first |
| 6 | SWR | p2 = 256ρ², so ρ = √(p2 / 256) and SWR = (1 + ρ) / (1 - ρ); p1 unused [1, p. 17] (`swr_from_reply`) |
| 7 | frequency | p1 p2 (period) |
| 9 | tune OK | p1 p2 = 0 |
| 10 | tune failed | p1: 0 no RF, 1 RF lost, 2 above threshold |
| 11 | version | p1 p2 raw |
| 12 | clear done | any |
| 13 / 14 | standby / active | any |
| 15 | store done | p1 p2 = 0 |
| 16 | SWR threshold | p1 0-6 |
| 17 | auto tune status | p1 0 off, 1 on |
| 19 | live update status | p1 0 off, 1 on |

Frame validation (`parse_reply`):
- The first byte must be A5. Up to 16 stray bytes ahead of an A5 are skipped. With more, or
  with fewer than 4 bytes in the frame, the reply is *malformed*.
- The type must be one of the replies above, and each parameter must be in its range.
- After an expected reply, anything that arrives within 50 ms must be whole, valid frames.
  Anything else is *malformed* ("misaligned"), as gale-rx checks after the FT-897D's 03
  (`tools/gale_rx.py`, `CatPort._check_quiet`). There is no checksum, so a truncated reply
  followed by the next frame would otherwise read as a plausible value. The test
  `test_truncated_then_live_frames_is_misalignment_not_a_value` shows the case.
- Live frames (5, 18, 6) that arrive while another reply is awaited are discarded and
  counted (`live_frames_discarded`).

Timeouts and retries (`Timing`):
- An expected reply gets 0.5 s.
- A read (41, 60, 61, 62, 46) is tried 3 times, with 0.2 s of quiet and a cleared input
  between tries.
- Set commands have no known reply. Whether sets are acknowledged is UNVERIFIED. Frames that
  arrive within 0.1 s after a set are read, validated and applied as echoes, but none is
  required, and a set is never retried blind.
- After 67, the daemon waits 0.4 s for L, C and HiLo frames.
- A memory tune gets 6 s and a full tune 20 s (**UNVERIFIED**). A tune is never retried.
- After every command write, 50 ms of settle (`settle`) before the next pulse.

## 3. Alex's rules and how each is enforced

1. **Auto tune (59) off at start-up, always.** At every open, `Tuner.start` sends 59, then 64,
   then 41. 58 (auto on) is on the `NEVER` list, so no path can send it. If the tuner does not
   answer 41, 59 and 64 have still gone out (`test_tuner_silent`).
2. **Relays change only with RF off; refuse if keyed.** Before each relay command, `_send` calls
   `_require_unkeyed`, which does two things:
   - It reads forward power (60). At 1.00 W or more (`RF_ON_CW` = 100, in hundredths of a
     watt), RF is on and the command is refused. If the read fails, the RF state is unknown and
     the command is refused.
   - It asks the keyed probe (section 4). If the radio is keyed, or the probe cannot tell, the
     command is refused.

   **The 1.00 W limit.** Alex ruled on 2026-12-03 to raise the limit from 0.1 W to 1.00 W. The
   evidence came from the Gangleri bench on 2026-12-03 (the read-only walk, run 3). With the
   radio unkeyed and no carrier, the tuner read 0.09 W forward once and 0.00 W later, and
   0.12 W reflected. At 0.1 W, that sensor noise failed the walk's step 4 idle check.
   `RF_ON_CW` is the one limit. It serves this forward check and the walk's step 4 idle check,
   which tests forward and reflected power. gale-term's `TUNER_RF_ON_W` is held equal to it.
   gale-key's unkeyed check (the keyed probe) stays the primary guard. 1 W is far below any
   real carrier.

   The check repeats before every relay command, so a three-command `tuner_set` checks three
   times. The test `test_rule2_probe_rechecked_before_each_relay_command` shows 66 is not sent
   when the probe turns keyed after 65. Reads and store are not relay commands and are allowed
   while keyed.
3. **Tune (5, 6) is a transmit event.** It is refused (`refused-tx-locked`) while the TX gate is
   shut. **The gate opens only from the station's own gates** (Alex's ruling 2, 2026-12-03). On
   hardware the one place it opens is `open_tx_gate` in `tools/ldg_tune_walk.py`. It opens only
   after the core's bench `step_prepare` has passed for the amateur service, with the bench tone,
   and with the dummy load confirmed in the core's `steps`. The hand-edited `tx-unlocked` key no
   longer opens anything on hardware:
   - **The daemon on a real port** builds `TxGate(False)`, whatever the configuration says.
     `tuner_tune` there always answers `refused-tx-locked`. A real-port configuration with
     `tx-unlocked = yes` is refused at start as `bad-config`, so a stale `yes` fails closed.
   - **The daemon under `serve --simulate`** still reads `tx-unlocked`. That serves gale-term's
     and gale-web's tuner screens against the simulator. No port is opened there and nothing can
     key.

   No socket command opens the gate, and nothing in this tool writes the configuration.
   `tests/test_ldg_tuner.py` (`test_no_socket_command_opens_the_gate`) and
   `tests/test_ldg_tune_walk.py` (class `Gate`) pin all of this. Even with the gate open:
   - `tuner_tune` needs `confirm` to be exactly the string `"Y"`, which the operator's keyboard
     y produces in gale-term.
   - The opcodes 5 and 6 leave `_send` only from `Tuner.tune`.

   - Immediately before the 5 or 6 frame, `Tuner.tune` reads forward power (60). Above 25 W
     (`MAX_TUNE_W`), or when the read fails, the tune is refused (`refused-power`) and nothing
     more is sent. 25 W itself is allowed. The FT-897D roll-back is unconfirmed, so 25 W is the
     ceiling.
   - With a channel named (rule 7), the tuner must be on the channel's ant_tx
     (`refused-antenna`).

   The tune path sets no power: the keying side does. The 60 read is the tuner's check of that
   carrier, made once before the tune frame. A carrier that rises after the read is not seen.
   EMCON is not visible to this daemon, because the core holds it. On hardware the tune walk
   meets both: the bench step's key passes gale-key's gates (EMCON among them), and the walk
   reads 60 on every poll of the carrier, not once.
4. **RF-free recall is allowed now.** On a channel change the core sends `tuner_recall
   {freq_hz}`. The daemon sends 67 with the period, then 65, 66 and 8 or 9, each under rule 2.
   The values come from the tuner's own answer to 67 if it gives L, C and HiLo. Otherwise they
   come from the memories table (section 6, P3). If neither has the frequency, nothing changes
   and the reply says `"source": "none"`. Recall works while gale-rx is receiving, because the
   probe reads gale-rx's lock as not keyed (section 4).
5. **A failed tune sends 57 (bypass) and reports the reason.** The reasons are a 10 reply (no
   RF, RF lost, above threshold), no reply within the timeout, or a malformed reply. Bypass is a
   relay command, so rule 2 still applies. The tune walk calls
   `Tuner.tune(kind, bypass_on_fail=False)` and sends 57 itself, after the unkey and after PTT-off
   is confirmed. The daemon retries 57 every 0.25 s for up to 5 s
   while RF is on. If RF stays on, the reply says `"bypass": "refused: <why>"` and the relays
   are not touched.
6. **Live updates off (64); poll 60/61/62.** 64 is sent at every start, and 63 is on the
   `NEVER` list. The daemon polls the three meters every `poll-s` seconds (default 2). If live
   frames keep arriving after 64 (**UNVERIFIED**: the live frame's form), they are discarded
   and counted, and the status block shows the count.
7. **Each channel assigns the antenna port for receive and for transmit.** Alex, 2026-11-25:
   *"The tuner will possibly have both antennas connected, and simple way of managing that is
   just assign the ant1 or 2 by channel tx and rx."* Each channel has `ant_rx` and `ant_tx`,
   1 or 2, both 1 by default. The core holds them in its channel record (section 5.7), and
   names them in `tuner_channel`.
   - **Channel change**, RF off: select ant_rx (10 or 11), then the recall (rule 4) on that
     port.
   - **Before a transmit**, RF off: `tuner_pre_tx` selects ant_tx when the tuner is on another
     port, then recalls on it.
   - **After the transmit**, RF off: `tuner_post_tx` selects ant_rx again and recalls on it.
   - Every one of these is a relay command under rule 2. While keyed, while the tuner reads
     forward power, or when either cannot be told, the switch is refused (`refused-keyed`)
     and the port is not changed.
   - **The tuner's memories are per port** (**UNVERIFIED**, question 15). So a tune and a store
     go on ant_tx. With a channel named, `tuner_tune` and `tuner_store` are refused
     (`refused-antenna`) unless the port last sent is the channel's ant_tx.
   - Neither `tuner_pre_tx` nor `tuner_post_tx` sends anything when the tuner is already on
     the port and this channel's recall already ran there. A `tuner_recall`, `tuner_bypass`,
     `tuner_antenna`, `tuner_set` or failed tune moves the relays outside that sequence, so the
     next `tuner_pre_tx` or `tuner_post_tx` recalls again.
   - The daemon keeps the channel from the moment `tuner_channel` is accepted, even when the
     switch is then refused or the tuner is absent. The next `tuner_pre_tx` or
     `tuner_post_tx` then selects and recalls for it. A reconnect keeps it.

## 4. How the daemon knows the radio is keyed

`KeyedProbe.check()` returns `(keyed, why)`. **It never opens the SCU-17 CAT port.** Opening
that tty raises RTS and DTR inside `open(2)` (the docstring of `CatPort` in
`tools/gale_rx.py:373-379`). The probe does only these things:
- `stat` on the configured by-id link;
- reads sysfs to confirm the link is the SCU-17 (USB 10c4:ea70), interface 00;
- reads `/proc/locks`;
- reads `/proc/<pid>/cmdline` and `/proc/<pid>/comm`.

`test_probe_never_opens_the_cat_port` checks this.

Verdicts, in this order:

| What the probe finds | Verdict |
|---|---|
| `cat-port` unset, neither `/dev/scu17-cat` nor a by-id link named as the CP2105's interface 00, missing, or sysfs does not show 10c4:ea70 interface 00 | keyed (refuse) |
| `/proc/locks` unreadable, or a line in it unparseable | keyed |
| any process whose argv names `gale-key-watchdog`, or whose comm is that cut to 15 characters (`gale-key-watchd`, as the kernel keeps it) | keyed |
| gale-key's service does not answer `{"cmd": "status"}` on its socket (`gale-key-socket`, default `/run/gale-key/key.sock`) within 1 s, or answers anything but `"keyed": false` | keyed |
| a process that cannot be read during the scan | keyed |
| a lock (holder or waiter) on the CAT port's inode whose pid is ≤ 0 or unreadable | keyed |
| such a lock held by a process whose argv is not exactly gale-rx's (`rx-argv`) | keyed |
| a lock held only by gale-rx, with argv exactly `rx-argv` | **not keyed** |
| no lock on the CAT port, no gale-key watchdog, and gale-key's status says `"keyed": false` | **not keyed** |
| any unexpected exception | keyed |

Why this is sound, with sources:
- **gale-rx, the station controller, holds the CAT port.** It opens `/dev/scu17-cat`, the
  SCU-17's interface 00, with the exclusive lock, in `cat_open` (`tools/gale_rx.py`). It holds the
  port for as long as `run` keeps it open, and drops it only in `cat_drop` and `desync`. It is
  the only CAT writer on the station.
- **gale-key never opens the CAT port.** It never writes CAT and never tunes. Its PTT is the
  hardware line only, and CAT PTT is retired (`tools/gale_key.py`, module docstring). So a key
  takes no CAT lock. The probe reads a key from gale-key's own `status` and from its watchdog,
  never from the lock.
- **No frame gale-rx writes keys the radio.** Every CAT byte goes through `check_frame`
  (`tools/gale_rx.py`), the Yaesu family's allow-list, which admits no PTT command. **The "held
  by gale-rx means not keyed" verdict relies on this.** A change that lets gale-rx transmit
  must change this probe too. A lock held by any other program is a CAT writer the station does
  not know, and it counts as keyed.
- **gale-key is a long-running service** (docs/gale-tx.md, "gale-key: the station's one keying
  service"). Its process is alive whether or not it is keying, so the probe asks it instead: the
  service's `status` reply carries `keyed`. The service answers one request at a time, so during a
  key the status call waits and times out, which also reads as keyed. A service that is down, or
  a reply that does not say `"keyed": false`, reads as keyed (fail safe).
- **gale-key's watchdog acts without any CAT port.** It clears the PTT lines on the descriptor it
  was handed. It lives only around a key, so a live `gale-key-watchdog` counts as keyed whatever the lock and the status say.
- **The radio's dial and mode are the controller's.** gale-rx tunes the radio by CAT for every
  send and step, under its claim, before it orders gale-key's key
  (`docs/station-controller.md`, "Local requests: the steps"). So while gale-rx holds the lock,
  a key can still be in progress. The probe tells that from gale-key's status and watchdog
  (above), not from the lock.
- gale-rx's argv is matched exactly. The systemd user unit runs `/usr/bin/python3 -I
  %h/.local/lib/greybeard-ale/rx-sched/gale_rx.py run` (`scripts/install_rx_sched.sh:111`).
  `DEFAULT_RX_ARGV` is that argv with `%h` expanded for the user the daemon runs as. Set
  `rx-argv` when the install differs. `gale_rx.py decode` and `gale_rx.py check` do not match.

What the probe cannot see:
- A hand-keyed microphone PTT, or VOX. The 60 read before every relay command covers those,
  because the tuner itself reads forward power.
- A process hidden by `hidepid` on `/proc`. gale-key runs as the same user, so it is visible.

## 5. The socket contract, protocol `ldg-tuner/1`

### 5.1 Socket

- **Type:** Unix domain stream socket (`AF_UNIX`, `SOCK_STREAM`).
- **Path:** the `socket` key in the configuration, or `serve --socket PATH`. The default is
  `$XDG_RUNTIME_DIR/ldg-tuner/control.sock`, or `<repo>/local/tuner/ldg-tuner/control.sock`
  when `XDG_RUNTIME_DIR` is unset. For the user unit on munin that is
  `/run/user/<uid>/ldg-tuner/control.sock`.
- **Permissions:** the directory is 0700 and the socket is 0600, both owned by the daemon's
  user. Only that user (and root) can connect, so the forwarder runs as the same user. A
  different arrangement needs a change here, not a chmod by hand.
- If a stale socket file is found at start-up, it is removed. If another daemon answers on it,
  the new daemon refuses to start.

### 5.2 Framing

- UTF-8 JSON, **one object per line**, each line ended by `\n` (a `\r` before it is
  tolerated). Blank lines are ignored.
- **One request line gets exactly one reply line**, in the order the requests were sent on
  that connection. A client may pipeline requests or open a new connection for each.
- **Maximum line length: 4096 bytes**, newline included. A longer line gets one
  `bad-request` reply, and the daemon closes the connection.
- **Request:**
  `{"id": <id>, "cmd": "<command>", "args": {<arguments>}}`
  - `id` is optional: a string of at most 64 characters, or an integer below 2^53 in absolute
    value. It is echoed in the reply; a missing id comes back as `null`.
  - `cmd` is one of the ten commands below.
  - `args` is optional when the command takes none. When it takes some, it must hold
    **exactly** the listed keys, plus any of the keys listed as optional, each of exactly the
    listed JSON type. A boolean is not an integer, and `7.0` is not an integer.
  - Any other key in the request is refused.
- **Reply:**
  - `{"protocol": "ldg-tuner/1", "id": <id>, "ok": true, "cmd": "<command>", "result": {...}, "tuner": {<status block>}}`
  - or `{"protocol": "ldg-tuner/1", "id": <id>, "ok": false, "cmd": "<command or null>", "error": {"code": "<code>", "reason": "<text>"}, "tuner": {<status block>}}`
- `protocol` changes when the contract changes incompatibly. A client checks it. A field added
  to `result` or to the status block is a compatible change and does not change `protocol`.
  So is a new command, a new optional argument, and a new error code on a path that a client
  of an earlier revision can reach only by sending something new. The exception is
  `refused-power` on `tuner_tune`, which any client can now get: its action is "show it", as
  for every refusal.
- The status block's `contract_rev` counts compatible revisions inside `ldg-tuner/1`. A client
  that needs a command checks for it there.

  | `contract_rev` | adds |
  |---|---|
  | absent (1) | P0: the first seven commands |
  | 2 | `tuner_channel`, `tuner_pre_tx` and `tuner_post_tx`; the status block's `contract_rev` and `channel`; the codes `refused-antenna`, `refused-power` and `refused-no-channel`; the 25 W read before a tune; a memories table keyed by port |
  | 3 | `relays.port_by`; the channel's `post_tx_pending` and `post_tx_pending_since`; the simulator's `fwd_w` (section 7) |
- No reply, log line or status field carries a frequency. The caller knows what it sent.

### 5.3 Commands

| cmd | args (JSON types and ranges) | result on success |
|---|---|---|
| `tuner_status` | none | `{}` (read the `tuner` block). Does no serial I/O; answers at once. |
| `tuner_recall` | `freq_hz`: integer, 1800000 to 54000000 | `{"source": "tuner"\|"memories"\|"none", "applied": bool, "L": int, "C": int, "hilo": "hi"\|"lo"}`. L, C and hilo are present only when `applied` is true. |
| `tuner_bypass` | none | `{"bypass": true}` |
| `tuner_antenna` | `port`: integer, 1 or 2 | `{"antenna": 1\|2}` |
| `tuner_set` | `L`: integer 0-127; `C`: integer 0-127; `hilo`: string `"hi"` or `"lo"` | `{"L": int, "C": int, "hilo": "hi"\|"lo"}` |
| `tuner_tune` | `kind`: string `"memory"` or `"full"`; `confirm`: string, must be exactly `"Y"` | `{"kind": ..., "ok": true, "reason": null, "at": "<UTC>"}` |
| `tuner_store` | none | `{"stored": true}` |
| `tuner_channel` | `freq_hz`: integer, 1800000 to 54000000; optional `ant_rx`: integer, 1 or 2 (default 1); optional `ant_tx`: integer, 1 or 2 (default 1) | `{"antenna": <ant_rx>, "role": "ant_rx", "switched": bool, "recall": <tuner_recall's result>}` |
| `tuner_pre_tx` | none | `{"antenna": <ant_tx>, "role": "ant_tx", "switched": bool, "recall": <tuner_recall's result> or null}` |
| `tuner_post_tx` | none | `{"antenna": <ant_rx>, "role": "ant_rx", "switched": bool, "recall": <tuner_recall's result> or null}` |

`switched` is true when 10 or 11 was sent. `recall` is null when nothing was sent, because
the tuner was already on that port with this channel's recall applied (rule 7).
`tuner_antenna` remains the operator's direct port select. Under a channel it is an override:
it does not change the channel's ant_rx or ant_tx.

A failed tune is an error reply (`tune-failed`). The `tuner.last_tune` block then carries
`reason` and `bypass`.

### 5.4 The `tuner` status block

Every reply carries it. Its values come from the daemon's state and the probe at the time of
the reply.

| field | type | meaning |
|---|---|---|
| `protocol` | string | `"ldg-tuner/1"` |
| `contract_rev` | int | the compatible revision inside `ldg-tuner/1` (section 5.2); 3 now |
| `channel` | object or null | the channel `tuner_channel` named last: `ant_rx` 1/2, `ant_tx` 1/2, `recalled_on` (1/2, the port this channel's recall last ran on, or null), `post_tx_pending` (bool) and `post_tx_pending_since` (UTC or null): see section 5.7. null until the first `tuner_channel`. Never a frequency. The port the tuner is on is `relays.antenna`. |
| `present` | bool | the tuner answered at the last open, and no I/O error since |
| `port` | string | `"ok"`; `"absent"` (port check or open failed); `"no-answer"` (opened, but no valid reply); `"closed"` (not tried yet) |
| `port_error` | string or null | why `port` is not `"ok"` |
| `version` | [int, int] or null | the 11 reply's p1 and p2, raw |
| `auto_tune` | string | `"off-sent"` once 59 has gone out since open; otherwise `"unknown"`. There is no read-back. |
| `live` | string | `"off-sent"` once 64 has gone out since open; otherwise `"unknown"` |
| `keyed` | bool | the probe's verdict now (section 4); true also when it cannot tell |
| `keyed_why` | string | the probe's reason |
| `tx_locked` | bool | true while the TX gate is shut (rule 3) |
| `tx_why` | string | the gate's reason |
| `relays` | object | what the daemon last **sent**, not read back (no read-back command exists): `L` int 0-127 or null, `C` int 0-127 or null, `hilo` `"hi"`/`"lo"`/null, `antenna` 1/2/null, `bypass` bool or null, `source` `"set"` or `"unknown"`, `port_by` (who sent `antenna`, section 5.7). After a bypass, L and C show 0 (**UNVERIFIED**). |
| `meter` | object or null | the last poll: `fwd_w` (W, float), `ref_w` (W, float), `swr_raw` ([int, int], the 6 reply raw), `swr` (float, from the 6 reply by the manual's formula, section 2), `swr_from_fwd_ref` (float ratio, or null with no forward power), `at` (UTC, `YYYY-MM-DDTHH:MM:SS.mmmZ`) |
| `last_tune` | object or null | `kind`, `ok` (bool), `reason` (null, `"no-rf"`, `"rf-lost"`, `"above-threshold"`, `"timeout"` or `"malformed-reply"`), `at` (UTC), and on failure `bypass` (`"sent"`, `"refused: <why>"` or `"failed: <why>"`) |
| `last_error` | object or null | the last tuner-side error: `code`, `reason`, `at` |
| `busy` | string or null | the command holding the tuner now |
| `live_frames_discarded` | int | live frames seen since open (rule 6 says there should be none) |
| `stray_frames` | int | frames or bytes that were not the reply awaited |
| `unverified` | [string] | the open hardware points (section 9) |

### 5.5 Error codes

| code | when | client action |
|---|---|---|
| `bad-request` | not JSON, not an object, not UTF-8, an unknown request key, a bad `id`, or a line over 4096 bytes | fix the request |
| `unknown-cmd` | `cmd` is not one of the ten | fix the request |
| `refused-args` | args missing, extra, of the wrong type, or out of range | fix the request |
| `refused-confirm` | `tuner_tune` without `confirm: "Y"` | only the operator's y may send it |
| `refused-no-channel` | `tuner_pre_tx` or `tuner_post_tx` before any `tuner_channel` | send `tuner_channel` first |
| `refused-antenna` | `tuner_tune` or `tuner_store` with a channel named, while the port last sent is not its ant_tx (rule 7) | `tuner_pre_tx` with RF off, then retry |
| `refused-power` | `tuner_tune` while the tuner reads more than 25 W forward, or when forward power cannot be read (rule 3) | lower the power to 25 W or less; never key above it for a tune |
| `refused-tx-locked` | `tuner_tune` while the TX gate is shut: always, on a real port (rule 3). Reason: `TX is locked: transmit is pinned to gale-tx/WAV, and a tune is a transmit` | show it; there is nothing to retry |
| `refused-keyed` | a relay command while keyed, while the tuner reads forward power, or while either cannot be told. The reason names which and ends `; <command> refused`, for example `the CAT port is held by a program other than gale-rx: treated as keyed; set_l refused` | retry after RF is off |
| `tuner-absent` | the tuner's port cannot be checked or opened, or nothing answers at open | show it; the daemon retries the open on each command and every 20 s |
| `timeout` | an expected reply did not come after all tries | retry later; `port` becomes `"no-answer"` |
| `malformed` | a reply failed validation (section 2) | as for timeout |
| `io` | the write to the port failed | as for tuner-absent |
| `tune-failed` | a tune ended in a 10 reply, a timeout or a malformed reply. `last_tune` has the reason and the bypass outcome. | show it |
| `busy` | the tuner was held by another request for longer than 25 s | retry |
| `internal` | a defect in the daemon | report it |

A refused relay command is never partly retried by the daemon. If 65 went out and 66 was then
refused, the reply is `refused-keyed`, and `relays` shows what was sent.

### 5.6 Timing and concurrency

- The daemon accepts **any number of clients**. Every command that talks to the tuner holds one
  lock. A command waits up to 25 s for that lock, then answers `busy`.
- `tuner_status` does not take the lock.
- The poller polls the meters every `poll-s` seconds when the lock is free.
- Typical times with the tuner answering:
  - `tuner_set` or `tuner_recall`: about 0.1 to 0.5 s (a 60 read and a quiet window per relay
    command). `tuner_channel`, `tuner_pre_tx` and `tuner_post_tx`: a recall, plus one relay
    command when the port changes.
  - `tuner_tune`: up to 6 s (memory) or 20 s (full), plus up to 5 s waiting for RF off before a
    bypass.
  - With the tuner silent, a relay command fails in about 2 s.
- **A client sets its read timeout to at least 30 s.**

### 5.7 What the forwarder (appliance-core) must do

- Forward `tuner_tune` only on the operator's keyboard y, and only with EMCON off. The core
  holds EMCON, and this daemon cannot see it. Never synthesise `confirm: "Y"`.
- Keep the radio at 25 W or less for a tune, unless the FT-897D roll-back is confirmed. Power is
  set by the keying side, not by the tuner. The daemon refuses a tune when it reads more than
  25 W just before the tune frame, but it cannot see a carrier that rises after that.
- Hold `ant_rx` and `ant_tx` in the channel record, 1 or 2, both 1 when absent (rule 7). A
  record written before these fields existed reads as 1 and 1.
- Send `tuner_channel {freq_hz, ant_rx, ant_tx}` on a channel change, in place of
  `tuner_recall`. `tuner_recall` stays for a recall with no channel.
- The station controller (gale-rx) orders every key, so it runs steps 1 and 3 itself, on the
  daemon's socket (`docs/station-controller.md`, "The tuner"). A forwarder sends neither around
  a key of the controller's.
- Around every transmit on the channel, in this order. A keying process (gale-key) is itself
  "keyed" to the probe (section 4), so steps 1 and 3 run before it starts and after it and
  its watchdog have exited:
  1. `tuner_pre_tx`, with RF off. **Do not key unless it answers `ok`.** On `refused-keyed`,
     the radio is keyed or RF is on: the port is unknown for this transmit. On
     `tuner-absent`, `timeout`, `malformed` or `io`, the port is unknown.
  2. Key and transmit. For a tune, this is the ≤ 25 W carrier, then `tuner_tune`, then
     `tuner_store` if wanted, all on ant_tx.
  3. `tuner_post_tx`, once the radio is unkeyed and RF is off. On `refused-keyed`, retry until
     it answers `ok`, because the receiver is on ant_tx until it does.
- **What the status block shows about this sequence** (contract_rev 3):
  - `tuner.channel.post_tx_pending` is true from the first `tuner_post_tx` that did not answer
    `ok` (any error: `refused-keyed`, `tuner-absent`, `timeout`, `malformed`, `io`, `busy`),
    until a `tuner_post_tx` or a `tuner_channel` answers `ok`. A refused `tuner_channel` does
    not clear it. `tuner.channel.post_tx_pending_since` is the UTC of that first try, the same
    through every retry, and null when nothing is pending. Show it as the reason the receiver
    is still on ant_tx: "RX on antenna `relays.antenna` (ant_tx): return to ant_rx pending since
    `post_tx_pending_since`", with `last_error` for why.
  - `tuner.relays.port_by` says who sent the port in `relays.antenna`:
    | value | the port was sent by |
    |---|---|
    | `"channel"` | `tuner_channel` (ant_rx) |
    | `"pre_tx"` | `tuner_pre_tx` (ant_tx) |
    | `"post_tx"` | `tuner_post_tx` (ant_rx) |
    | `"operator"` | `tuner_antenna` |
    | `"recall"` | `tuner_recall`, when the memories table's entry selected its port because no port had been sent since open (section 6) |
    | `"unknown"` | nobody since open: the power-up port is **UNVERIFIED** on the bench (question 15). Also when the tuner reports, in an antenna (4) frame, a port other than the one sent. |

    A command that leaves the port as it was (no 10 or 11 sent) leaves `port_by` as it was,
    with one exception: a `tuner_pre_tx` that finds the tuner already on ant_tx and recalls
    there sets `"pre_tx"`, because the core's pre-TX step owns the port for the transmit. A
    `tuner_pre_tx` that sends nothing at all (this channel's recall already ran on ant_tx)
    leaves it. A refused switch leaves both. A reconnect resets it to `"unknown"`.
- Pass `refused-keyed`, `refused-tx-locked`, `refused-antenna` and `refused-power` through to
  the operator as they are.

### 5.8 Worked examples

Each pair is one request line and its reply line. The `tuner` block is cut to `{...}` after
the first example. The frequency is the range's lower bound, a format example rather than a
channel.

```
> {"id":1,"cmd":"tuner_status"}
< {"protocol":"ldg-tuner/1","id":1,"ok":true,"cmd":"tuner_status","result":{},"tuner":{"protocol":"ldg-tuner/1","present":true,"port":"ok","port_error":null,"version":[1,2],"auto_tune":"off-sent","live":"off-sent","keyed":false,"keyed_why":"the CAT port is held by gale-rx (receive only)","tx_locked":true,"tx_why":"TX is locked: transmit is pinned to gale-tx/WAV, and a tune is a transmit","relays":{"L":null,"C":null,"hilo":null,"antenna":null,"bypass":null,"source":"unknown"},"meter":{"fwd_w":0.0,"ref_w":0.0,"swr_raw":[0,0],"swr_from_fwd_ref":null,"at":"2026-11-25T18:00:02.120Z"},"last_tune":null,"last_error":null,"busy":null,"live_frames_discarded":0,"stray_frames":0,"unverified":["RS-232 or TTL levels","..."]}}

> {"id":2,"cmd":"tuner_recall","args":{"freq_hz":1800000}}
< {"protocol":"ldg-tuner/1","id":2,"ok":true,"cmd":"tuner_recall","result":{"source":"tuner","applied":true,"L":30,"C":40,"hilo":"lo"},"tuner":{...}}

> {"id":3,"cmd":"tuner_recall","args":{"freq_hz":1800000}}
< {"protocol":"ldg-tuner/1","id":3,"ok":true,"cmd":"tuner_recall","result":{"source":"none","applied":false},"tuner":{...}}

> {"id":4,"cmd":"tuner_bypass"}
< {"protocol":"ldg-tuner/1","id":4,"ok":true,"cmd":"tuner_bypass","result":{"bypass":true},"tuner":{...}}

> {"id":5,"cmd":"tuner_antenna","args":{"port":2}}
< {"protocol":"ldg-tuner/1","id":5,"ok":true,"cmd":"tuner_antenna","result":{"antenna":2},"tuner":{...}}

> {"id":6,"cmd":"tuner_set","args":{"L":12,"C":99,"hilo":"lo"}}
< {"protocol":"ldg-tuner/1","id":6,"ok":true,"cmd":"tuner_set","result":{"L":12,"C":99,"hilo":"lo"},"tuner":{...}}

> {"id":7,"cmd":"tuner_set","args":{"L":12,"C":99,"hilo":"lo"}}
< {"protocol":"ldg-tuner/1","id":7,"ok":false,"cmd":"tuner_set","error":{"code":"refused-keyed","reason":"gale-key is running: keyed; set_l refused"},"tuner":{...,"keyed":true,...}}

> {"id":8,"cmd":"tuner_tune","args":{"kind":"full","confirm":"Y"}}
< {"protocol":"ldg-tuner/1","id":8,"ok":false,"cmd":"tuner_tune","error":{"code":"refused-tx-locked","reason":"TX is locked: transmit is pinned to gale-tx/WAV, and a tune is a transmit"},"tuner":{...}}

> {"id":9,"cmd":"tuner_tune","args":{"kind":"full","confirm":"y"}}
< {"protocol":"ldg-tuner/1","id":9,"ok":false,"cmd":"tuner_tune","error":{"code":"refused-confirm","reason":"tuner_tune needs confirm \"Y\" (the operator's keyboard y)"},"tuner":{...}}

  With the gate open (not today), a successful and a failed tune:
> {"id":10,"cmd":"tuner_tune","args":{"kind":"memory","confirm":"Y"}}
< {"protocol":"ldg-tuner/1","id":10,"ok":true,"cmd":"tuner_tune","result":{"kind":"memory","ok":true,"reason":null,"at":"2026-11-25T18:01:00.410Z"},"tuner":{...}}
> {"id":11,"cmd":"tuner_tune","args":{"kind":"full","confirm":"Y"}}
< {"protocol":"ldg-tuner/1","id":11,"ok":false,"cmd":"tuner_tune","error":{"code":"tune-failed","reason":"tune failed: above-threshold; bypass sent"},"tuner":{...,"last_tune":{"kind":"full","ok":false,"reason":"above-threshold","at":"2026-11-25T18:01:09.002Z","bypass":"sent"},...}}

> {"id":12,"cmd":"tuner_store"}
< {"protocol":"ldg-tuner/1","id":12,"ok":true,"cmd":"tuner_store","result":{"stored":true},"tuner":{...}}

  A channel with ant_rx 1 and ant_tx 2, then a transmit on it (contract_rev 2):
> {"id":14,"cmd":"tuner_channel","args":{"freq_hz":1800000,"ant_rx":1,"ant_tx":2}}
< {"protocol":"ldg-tuner/1","id":14,"ok":true,"cmd":"tuner_channel","result":{"antenna":1,"role":"ant_rx","switched":true,"recall":{"source":"tuner","applied":true,"L":30,"C":40,"hilo":"lo"}},"tuner":{...,"contract_rev":2,"channel":{"ant_rx":1,"ant_tx":2,"recalled_on":1},...,"relays":{...,"antenna":1,...},...}}
> {"id":15,"cmd":"tuner_pre_tx"}
< {"protocol":"ldg-tuner/1","id":15,"ok":true,"cmd":"tuner_pre_tx","result":{"antenna":2,"role":"ant_tx","switched":true,"recall":{"source":"none","applied":false}},"tuner":{...}}
> {"id":16,"cmd":"tuner_post_tx"}
< {"protocol":"ldg-tuner/1","id":16,"ok":false,"cmd":"tuner_post_tx","error":{"code":"refused-keyed","reason":"gale-key is running: keyed; ant1 refused"},"tuner":{...}}
> {"id":17,"cmd":"tuner_post_tx"}
< {"protocol":"ldg-tuner/1","id":17,"ok":true,"cmd":"tuner_post_tx","result":{"antenna":1,"role":"ant_rx","switched":true,"recall":{"source":"tuner","applied":true,"L":30,"C":40,"hilo":"lo"}},"tuner":{...}}
> {"id":18,"cmd":"tuner_store"}
< {"protocol":"ldg-tuner/1","id":18,"ok":false,"cmd":"tuner_store","error":{"code":"refused-antenna","reason":"store goes on the channel's ant_tx (2), and the tuner is on antenna 1: send tuner_pre_tx with RF off first"},"tuner":{...}}
> {"id":19,"cmd":"tuner_tune","args":{"kind":"full","confirm":"Y"}}
< {"protocol":"ldg-tuner/1","id":19,"ok":false,"cmd":"tuner_tune","error":{"code":"refused-power","reason":"the tuner reads 40.00 W forward: a tune runs at 25 W or less (FT-897D roll-back unconfirmed); tune refused"},"tuner":{...}}

  With the tuner unplugged:
> {"id":13,"cmd":"tuner_bypass"}
< {"protocol":"ldg-tuner/1","id":13,"ok":false,"cmd":"tuner_bypass","error":{"code":"tuner-absent","reason":"the tuner is absent (tuner port open failed: SerialException)"},"tuner":{...,"present":false,"port":"absent",...}}
```

`ldg_tuner.py ctl CMD '{json args}'` sends one request and prints the reply.

## 6. Configuration

The configuration file is `local/tuner/ldg-tuner.conf`, or `--conf FILE`. Its lines are
`key = value`, and `#` starts a comment. It is local to the host and never committed, because
it carries serial numbers.

| key | meaning | default |
|---|---|---|
| `port` | the tuner adapter's `/dev/serial/by-id/` link. An adapter with no USB serial (Gangleri's Prolific PL2303, 067b:2303) is pinned by its physical USB socket instead: its `/dev/serial/by-path/` link, with `usb-serial` left out | none (tuner absent) |
| `usb-vendor`, `usb-product` | its USB ids, 4 hex digits each | none |
| `usb-serial` | its USB serial. Required with a by-id `port`. Absent or empty only with a by-path `port`, for an adapter that has no serial | none |
| `cat-port` | the SCU-17's interface 00: `/dev/scu17-cat` (tools/udev/99-greybeard-scu17-ports.rules) or its by-id link, for the probe only. It is never opened. sysfs must show 10c4:ea70 interface 00 either way. | none (probe says keyed) |
| `rx-argv` | gale-rx's exact argv, as a JSON list of strings | the installed unit's (section 4) |
| `gale-key-socket` | gale-key's service socket, asked for its status (`keyed`) before every relay command | `/run/gale-key/key.sock` |
| `tx-unlocked` | read only by `serve --simulate`: `yes` or `no`, the simulator's gate (rule 3). On a real port only `no` is taken, and it opens nothing; `yes` is refused | `no` |
| `socket` | control socket path | section 5.1 |
| `log` | JSON-lines log, which never carries a frequency | `local/tuner/ldg-tuner.jsonl` |
| `memories` | the per-channel memories table (P3) | `local/tuner/memories.json` |
| `poll-s` | meter poll interval, s | 2 |

An unknown key is refused.

The memories table is private and not yet populated. Its form is
`{"channels": [{"name": "<net channel>", "freq_hz": int, "L": 0-127, "C": 0-127, "hilo":
"hi"|"lo", "antenna": 1|2}]}`. `antenna` is the port the L and C were stored on, because
memories are per port (rule 7). An entry without it is port 1, and a frequency may have one
entry per port. Entries with values out of range are ignored. Recall uses an entry only when
the tuner does not answer 67 with its own memory. It takes the entry for the port last sent.
If no port has been sent since open, it takes port 1's entry, else port 2's, and selects that
port before setting L and C. The table never sets the port otherwise. The channel's `ant_rx`
and `ant_tx` are not in this table: they come from the core in `tuner_channel`.

### The tuner's port

The port is pinned one of two ways, by Alex's ruling of 2026-12-03:
- **by serial:** `usb-serial` set, and `port` a by-id link carrying it (a by-path link is also
  accepted); sysfs must show that serial;
- **by USB socket:** `usb-serial` absent or empty, and `port` a `/dev/serial/by-path/` link;
  sysfs must show no serial for the device. This is for an adapter with no USB serial only.

`check_tuner_port` refuses each of these:
- a raw `/dev/tty*` path, or any path that is neither a by-id nor a by-path link;
- a by-id link with no `usb-serial` configured;
- a by-id link whose name does not carry the configured serial;
- a link that does not resolve to `/dev/ttyUSB*` or `/dev/ttyACM*`;
- a sysfs vendor or product that differs from the configuration;
- with `usb-serial` set, a sysfs serial that differs from it;
- with no `usb-serial`, a device whose sysfs shows a serial: pin that adapter by serial instead;
- a target that is not a character device;
- **the SCU-17 (10c4:ea70) on any interface**, whatever the configuration says. Interface 01
  keys the radio on RTS, and this tool pulses RTS before every command.

It opens nothing. The port is then opened at 9600 8N1, with no flow control, RTS and DTR low
before open, and an exclusive lock.

munin's serial guards stay as they are. rayven is deliberately not in `dialout`, and
ModemManager is masked. The tuner's port gets its own udev rule, pinned by its USB vendor,
product and serial, with an ACL for rayven only, on the model of
`tools/udev/99-greybeard-scu17-ports.rules` (the SCU-17's ports by serial: `/dev/scu17-cat`,
`/dev/scu17-ptt` root:gale-ptt 0660). Do not add rayven to `dialout`. The rule is a P1
step (section 10), because the unit's USB ids are not known yet.

## 7. The simulator

`tools/ldg_tuner_sim.py`:
- `SimLine` stands where the serial line stands. It records every RTS edge and write with
  `time.monotonic()`.
- `SimTuner` answers the protocol and records each command with the pulse that preceded it.
  If the pulse is missing or short, the command is ignored, as the manual implies (switchable).
- It has two antenna ports with separate memories (`port_memories`, port -> period -> L, C,
  HiLo). 46 stores into the selected port's memory. 67 answers from it. `memories` is the
  selected port's. `tunes` records the port selected at each tune command.

The switchable behaviours (`BEHAVIOURS`), one per unverified point or failure:

| behaviour | values |
|---|---|
| `require_rts_pulse` | true, false |
| `reply_mode` | `normal`, `silent` (wrong levels or wiring), `inverted` (RS-232 into TTL or the reverse), `garbage_prefix`, `truncated`, `bad_sync`, `bad_type`, `out_of_range` |
| `ignore_live_off` | live frames keep coming after 64 |
| `echo_sets` | sets answered with 1, 2, 3 or 4; the antenna echo is 0 for port 1, 1 for port 2 |
| `announce_wake` | reply 0 (woken) ahead of each accepted command's replies |
| `status_replies` | 59 and 58 answered with 17 (auto status), 64 and 63 with 19 (live status) |
| `busy_s` | seconds after an accepted command in which a new pulse is not a wake (the command is ignored) |
| `tune_result` | `ok`, `no_rf`, `rf_lost`, `above`, `timeout` |
| `tune_delay_s` | seconds |
| `recall_applies` | 67 switches the relays itself |
| `byte_order` | `msb`, `lsb` |
| `reply_delay_s` | seconds |
| `fwd_w` | the forward power the tuner reads, W, 0 to 655.35 (default 0). At 1.00 W (`RF_ON_CW`) or more rule 2 refuses relay commands; above 25 W rule 3 refuses a tune. |

To run the daemon against it, for building a screen, use:

```
python3 -I tools/ldg_tuner.py --conf <conf> serve --simulate [--sim tune_result=above ...] [--sim-keyed yes] --socket <path>
```

For example, `--sim fwd_w=40` answers `tuner_tune` with `refused-power` (with `tx-unlocked =
yes` in a test configuration, simulator only), and every relay command with `refused-keyed`.

With `--simulate` no port is opened, and the keyed probe is a fixed answer (`--sim-keyed`,
default `no`). Only here does the TX gate come from the configuration's `tx-unlocked` (rule 3).

For the tune walk's tests, the simulator also has:

| behaviour or hook | values |
|---|---|
| `settings_replies` | true (default): 40 is answered with the L, C, HiLo and antenna replies (1, 2, 3, 4) |
| `antenna_report` | `actual` (default); `port2`: every antenna reply says port 2; `port2_on_settings`: only 40's does |
| `ref_w` | the reflected power the tuner reads with no timeline, W (default 0) |
| `SimTuner.rf` | a `Carrier`: forward and reflected power that follow a fake PTT timeline (`key`, `unkey`). The 6 reply is then 256ρ² from them. A tune ends in 10 p1 0 with no carrier at the tune command, and in 10 p1 1 when the carrier ends before `tune_delay_s`. After a 9, reflected power drops to the timeline's `tuned_ref_w` |

## 8. Tests

The suite is `python3 -I tests/test_ldg_tuner.py`, run with `TMPDIR` inside the worktree. The
`LDG tuner` row in `tests/run_all.py` (key `ldg_tuner.tests_ok`) runs the same suite.

The tests cover:
- every command and reply;
- the allow-list and the `NEVER` list;
- each of rules 1 to 6, including tune refused while TX is locked, relays refused while keyed
  or while the tuner reads RF, and the probe re-checked before each relay command;
- the RTS pulse timing, as recorded; one wake per command; the settle after each write, and a
  busy tuner that misses a wake without it; reply 0 (woken) never taken for an answer;
- the antenna reply (0 port 1, 1 port 2, anything else malformed), and that 10 and 11, not their
  hex readings, move the simulator's antenna;
- malformed, truncated, misaligned, inverted and silent replies, with retries;
- every probe verdict, against a fake `/proc` and `/sys`, and that the probe never opens the
  CAT port;
- the port identity checks;
- the socket: permissions, every command, every request error, pipelining, the absent and
  silent tuner, and that no frequency reaches a log or a reply;
- rule 7, in class `ChannelAntennas`:
  - a channel change selects ant_rx and recalls;
  - a transmit with ant_tx ≠ ant_rx switches before and back after, and with them equal sends
    nothing;
  - a switch while keyed or reading RF is refused and followed once RF is off;
  - tune and store are refused off ant_tx, and go to ant_tx's memory;
  - a tune above 25 W, or with power unread, is refused (`refused-power`), and 25 W is allowed;
  - a tune is still refused while TX is locked;
  - old tables and requests default to 1 and 1;
  - argument checks, and no frequency in the log or the replies;
- contract_rev 3, in classes `StatusFields` and `SimFwdW`:
  - `relays.port_by` for each value;
  - `post_tx_pending` set from the first failed `tuner_post_tx`, kept with its time through
    retries and a refused channel change, cleared by `tuner_post_tx` or `tuner_channel`;
  - `fwd_w` checked, and the daemon run as its own process with `--sim fwd_w=40` (refused-power
    and refused-keyed) and `fwd_w=25` (a tune allowed).

No test opens a serial port.

The walks have their own suites: `python3 -I tests/test_ldg_tuner_walk.py` for the read-only walk,
and `python3 -I tests/test_ldg_tune_walk.py` for the tune walk (section 1). The tune walk's
suite covers:

- every abort case, against fakes of the core's step port and gale-key's status and unkey
  sockets, which are made in `TMPDIR`;
- the unkey before 57 in every abort;
- the walk's command set;
- the one function that opens the TX gate;
- no frequency or call in its output.

## 9. UNVERIFIED: questions for the bench

1. Answered: the command and reply numbers are decimal [1, pp. 13-18; 5; 6]. Gangleri's bench,
   2026-12-03: reply 17 (auto status) to 59 (section 2).
2. Levels: is the DB-9 RS-232 or TTL? Check with a meter on TX before connecting an adapter.
3. Is the RTS pulse needed at all? Does a longer high (scheduler jitter) still work? What is CTS
   for?
4. Answered from the manual: the SWR reply (06) carries 256ρ² in p2, and SWR = (1 + ρ) / (1 - ρ)
   [1, p. 17]. The bench has not yet read it under a carrier.
5. The live frame: what does the tuner send with live on, and does 64 stop it?
6. 16-bit values (05, 18, 67): MSB first?
7. HiLo reply: is 1 Hi Z? (The antenna reply is 0 for port 1 and 1 for port 2 [1, p. 17].)
8. Are 65, 66, 8, 9, 10 and 11 acknowledged, and how?
9. 67: what does it answer, and does it switch relays itself?
10. Is the 67 period `20480 / MHz` rounded or truncated?
11. Does 57 (bypass) leave L and C at 0?
12. How long can a memory tune and a full tune take?
13. Does the unit power up in standby (44/45), and does it answer before 45?
14. Does the unit's auto-tune state survive power-off? 59 is sent at every open regardless.
15. Are the tuner's memories per antenna port, so that 46 stores for the selected port and 67
    answers from it (as the simulator does)? Does a port switch (10, 11) change L, C or HiLo
    by itself? Which port does the unit power up on? The app note says Ant Port 1 is the default
    at start, and that the last tuned setting is reset at the next power-up [4]; the bench has not
    confirmed it, so `port_by` still starts `"unknown"`.

## 9a. The tuner primitive (#111)

`tools/tuner_primitive.py` is one interface for a tuner (`TunerProvider`: `describe`, `select_port` with read-back,
`bypass`, `tune`, `recall`, `read`, `idle`, `stop`), with two providers today: `LdgProvider` (the walk's `LdgTarget`
plus the timed recall and the idle facts) and `SimProvider`. Every relay change is made with RF off, and the
primitive never keys: `tune` takes the gate the station opened. Built for today's station (Alex, 2026-12-09, "Build
for today's setup"): ANT1, the dummy load. ANT2 is listed as held in `describe()` and `select_port(2)` is refused,
until the station is reconfigured. The provider's line allows the tune walk's commands plus 67, 65, 66, 8 and 9 for
the recall, and never 11, 5, 58, 63, 46, 44 or 45.

`scan_check` decides whether a tuner serves a scanning plan for a transceiver: the tuner's recall max plus the radio's
tune order must fit in the service's Maximum Tune Time (MIL-STD-188-141B Annex B, TT1-8 in A.5.6.6.2.3), and every
channel of the plan needs a stored match, because a recall that answers `none` would need a keyed full tune, which is
never automatic. An unmeasured recall time, and a service with no Maximum Tune Time, refuse the check. The column is
not in the service table's schema yet (`docs/services.md`), so the caller gives it.

Tests: `tests/test_tuner_primitive.py`; T1 `agent_walk.py t1 --tuner`; choice `e6` runs `tuner_primitive.py live` on the
LDG after the read-only walk, unkeyed.

## 10. Phases

### P1: wiring, levels and receive-only operation (no RF from the tuner side)
- [ ] Read the unit's USB vendor, product and serial with the adapter plugged in. The terminal
      coordinator adds the udev rule on munin, pinned by those three, with an ACL for rayven
      only. Do not use `dialout`.
- [ ] Measure the DB-9's TX level (RS-232 or TTL) before connecting it to the adapter
      (question 2).
- [ ] Write `local/tuner/ldg-tuner.conf` on munin: `port`, `usb-*`, `cat-port`, and `rx-argv`
      if the gale-rx install differs. Leave `tx-unlocked = no`.
- [ ] `ldg_tuner.py check` and `ldg_tuner.py probe`: the probe says "held by gale-rx" while
      gale-rx runs, and "keyed" while gale-key runs.
- [ ] Start the daemon and check that 59, 64 and 41 are answered and the version is read
      (questions 1, 3, 13).
- [ ] `tuner_bypass`, then `tuner_set` with a few values while receiving, and listen for the
      relays (questions 7, 8, 11).
- [ ] `tuner_recall` on a channel change while receiving (questions 9, 10).
- [ ] Meter poll with no RF: fwd and ref read 0, and no live frames are counted (questions 4, 5,
      6).
- [ ] Answer section 9 in this document, and update `OPS`, `REPLY`, `parse_reply` and the
      simulator defaults to match.

### P2: one low-power tune into the dummy load, by the tune walk
The design is Alex's, approved 2026-12-03 (section 1, "The tune walk").
- [x] The carrier is the bench step's own: 1000 Hz for 5 s, at -10 dBFS, ordered by the controller
      through gale-key, under the DUMMY LOAD interlock. The FT-897D's panel power is 20 W, under
      the 25 W cap (rule 3), and the walk checks it by the tuner's forward reading.
- [x] The TX gate opens only in `ldg_tune_walk.open_tx_gate`, after the bench prepare passes with
      DUMMY LOAD confirmed. Nothing is set by hand.
- [x] Built and tested off air (`tests/test_ldg_tune_walk.py`): pass, no carrier, over 25 W, SWR
      2.0, each 10 reason, a silent tuner, a tune longer than the carrier, port 2 reported,
      gale-key keyed or exiting 5, an unkey ignored, SIGTERM under the carrier.
- [ ] The first keyed run on Gangleri, `python3 -I tools/ldg_tune_walk.py`: the coordinator's,
      after Alex has seen it. Record the result, the SWR and `tune_ms` (question 12).

### P3: antenna and memories per net channel
- [ ] `tuner_antenna` 1 and 2: confirm which jack each selects (question 15).
- [ ] `tuner_channel`, `tuner_pre_tx` and `tuner_post_tx` while receiving, with ant_rx ≠ ant_tx:
      listen for the port relay; check that a keyed radio refuses them.
- [ ] Per net channel: tune (P2 conditions), `tuner_store`, and record L, C, HiLo and antenna in
      the private `memories.json`, never in a tracked file.
- [ ] Check recall from the tuner's memory against the table for each channel.

## References

[1] LDG Electronics, *AT-200PC Computer Controlled Automatic Antenna Tuner, Operations Manual*,
    pp. 13-18 (the serial protocol, its commands and responses). Filed on saga at
    `~/msc-handoff/manuals/ldg_at-200pc_operating-manual.pdf`.
[2] Yaesu Musen, *FT-897D Operating Manual*, EH012M105, pp. 64-65 (CAT), as cited by
    `tools/gale_key.py` and `tools/gale_rx.py`.
[3] greybeard-ale, `tools/gale_rx.py`, `tools/gale_key.py`,
    `scripts/install_rx_sched.sh`, `docs/m8-dummy-load.md`: the line numbers in section 4 are at
    this document's commit.
[4] *MARS-ALE Application Note: Training and Operation of the LDG Electronics AT-200PC for use
    with MARS-ALE*, version 1.00, 25 February 2006: the wake by RTS or RF, one command per wake
    then sleep, live updates while RF is present, 9600 baud, Ant Port 1 as the default at start.
[5] MARS-ALE 2019 source, `ALE/ldg.h` (command and response numbers, decimal; preamble `0xA5`) and
    `ALE/ldg.cpp`, `LdgAtu::ldg_send_message` (RTS 5 ms on, 2 ms off, the 4-byte frame, 20 ms
    after), in the MARS source code library on saga.
[6] csylvain, *LDG-AT-200PC-Control-Program*, `at200pc.py` (GitHub, GPL-3.0): decimal command
    numbers, one command byte per write with no A5, replies read as 4 bytes starting with 165.
