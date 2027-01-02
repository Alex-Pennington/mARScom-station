# Improvement plan

Where greybeard-ale stands after the first on-air day (2026-11-21), and what to improve,
most valuable first. No frequencies here: plans, logs and the LQA database carry the
.qrg channels (CUI) and stay under `local/`.

## Done means

The stages, their order and the test that closes each are now in
[`integration-plan.md`](integration-plan.md). The table below is the 2026-11-21 view.

A working **ALE → MIL-STD-188-110A → MELPe** chain, receive and transmit (Alex,
2026-11-21). The ALE receiver is stage one. The stages to come:

| Stage | Receive | Transmit |
|---|---|---|
| ALE (141B) | working: scan, decode, LQA database | encoder exists (openALE/ale-core TX); needs a transmitter |
| 110A serial tone | every capture checked with m110a_rx (AUTO) in the hourly archive; result beside it on uror. None heard yet: the first captures were the ALE calls themselves | — |
| | decode them with the m110a modem (pennington_m110a_demod) | modulator |
| MELPe (MIL-STD-3005) | reference coder (private build on saga) decodes every 110A message at 2400/1200/600; chain test MELPe→110A→m110a_rx→MELPe bit-exact (2400L at 10 dB, 1200L at 6 dB, 600L at 0 dB) | encoder works (same tool) |
| Radio | RSP2 (receive only) | an HF transceiver with CAT (PC-ALE-PAL drivers) |
| Link control | — | ALE call / response / ack handshake, then 110A, on the linked channel |

Order: decode real 110A from the captures → MELPe decode of voice frames → ALE and
110A transmit on a transceiver → MELPe encode → the full linked exchange.

## Running now

| Piece | Host | Unit | Output |
|---|---|---|---|
| ale-scan: RSP2, window hops, channel cutting, WWV blocks | Gangleri | `ale-scan` (user) | `local/words-YYYYMMDD.jsonl`, `local/ale-scan.log`, `local/wwv/` |
| ale-engine: ALE decoders, ±500 Hz search | munin | `ale-engine` (user, linger) | `local/words.jsonl` |
| lqa_db: LQA database | munin | `ale-lqa` (user, linger) | `local/lqa.sqlite` |

Scan list: all 21 AUTO.QRG channels (MARS ALE, TAS NVIS SOUTH, HFN) in 4 windows,
8 s cycle. WWV clock sync every 4 h on the strongest band with 100 Hz sidebands.
First day: soundings from 4 stations decoded clean (0 Golay corrections, 42–48 votes,
SINAD 1–8 dB), WWV fix −11.5 ms ±3.1 ms.

Report: `ssh munin.internal python3 -I ~/greybeard-ale/bin/lqa_db.py --db ~/greybeard-ale/local/lqa.sqlite --report`

## 1. Hear more of each call (hop schedule)

A window is visited 2 s every 8 s. A station is decoded from its first address word
heard, so calls that start while we are elsewhere are joined late or missed.

- Measure first: from `transmissions`, how many start with a non-address word
  (joined mid-way) and how many are a single word. That is the miss rate.
- Acquire on DATA/REP when a following TIS/TWAS/TO confirms the grid, so a late
  join still recovers the whole call.
- Adapt dwell to the scan group: a station scanning N channels calls for about N x its
  dwell; our cycle must stay under that.
- Prefer windows by LQA history and time of day (propagation), not a fixed order.

## 2. More channels per window (CPU on Gangleri)

Gangleri cuts about 10 channels per window in real time (21 % of a core each at
8 MS/s). Groups like RGN4 DISCRETE (17 in a window) or STATIONMAPPER do not fit.

- One shared polyphase FFT filter bank per window: cost no longer grows with the
  channel count. The big step.
- Until then: a window plan at 4 MS/s halves the per-channel cost.

## 3. Decode deeper

- Soft decisions into Golay (per-symbol tone energies): the −7 dB losses
  (`docs/rx-baseline.md`).
- Word timing to the sample, not ±2 symbols (up to 16 ms slip in noise).
- Real-signal corpus: record I/Q of windows with traffic (to uror, the NAS) and replay
  them as regression tests, with `tests/score_vectors.py`-style scoring.

## 4. Better clock

- Rank WWV bands by 100 Hz BCD contrast, as phoenix-wwv's band scan does; carrier C/N0
  with a sideband check is a first cut.
- Correct the RSP2 TCXO drift between fixes (about +3.9 ms/h) from successive CLOCK
  fixes in `local/wwv/clock_history.jsonl`.
- Decoder state save/restore so each WWV block need not start cold: phoenix-wwv work,
  through Alex (its coordinator has wrapped).

## 5. LQA beyond "heard"

- Parse LQA command words (BER, SINAD reports) and AMD text into their own tables.
- Per-hour heard maps per station and channel; best channel per station now.
- Calls between other stations: who calls whom, on what, how often.

## 6. Operations

- Health check: alert when no words for N hours, ale-engine unreachable (front end
  fell back to local), sdrplay core dumps, ADC overload, peak dBFS above −6.
- Gain stepping per window from peak dBFS (night-time low bands), instead of the
  fixed LNA table.
- Log rotation, and archive words, the LQA database and I/Q captures to uror.
- Start at boot on Gangleri (a rebuilt stick re-enables phoenix-wwv's wwv-live:
  tell the phoenix-wwv side if that ever happens).
- README: the munin engine, the LAN link and LQA setup.
