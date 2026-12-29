# Modem RX event log

One JSON line per receive event, from every decoder on the station: the RSP2's captures
(`tools/modem_verdict.py`), and gale-rx's FT-897D recordings once the terminal coordinator wires
it in. The writer is `tools/rx_events.py`. Use it from Python, or call it from C++ or shell.

## Where it goes

```
STORE/greybeard-ale/TERMINAL/modem-rx/rx-YYYYMMDD.jsonl
```

This sits beside the scanner's `words`, `scan-log` and `wwv` directories, named the same way
(`scripts/install_scan_unit.sh`).

- `STORE` is `$GALE_STORE`, default `/srv/greybeard-store`, as in the scanner launcher
  (`scripts/ale_scan_gangleri.sh`).
- `TERMINAL` is `$GALE_TERMINAL`, else the host's short name.
- The day is the UTC day of the write.

The store is used only while it is a mount point and not mounted read-only. That is the
launcher's own test: a write to an unmounted store lands on the root filesystem, where it is
hidden once the store is mounted.

The writer moves to the fallback when either of these happens:

- the store fails that test;
- opening, writing, flushing or syncing a store file raises `OSError`.

It says so once on stderr, starting with the line in hand. It does not try the store again
for the rest of that writer's life, as `tools/daylog.py --fallback` does.

The fallback is `FALLBACK/rx-YYYYMMDD.jsonl`, where `FALLBACK` is one of these:

- `$GALE_RX_EVENTS_FALLBACK`;
- else `local/modem-rx` under the directory that holds `tools/` (a checkout) or `bin/` (the
  engine deploy). That is `~/greybeard-ale/local/modem-rx` on both hosts.

With no fallback, or when the fallback fails too, the write raises (CLI: exit 1).

Every line is flushed and then fsynced, on the store and on the fallback. Here the writer goes
further than `daylog.py`, which fsyncs only store lines. A line cut short by a failed write is
ended before the next line is written (`daylog.DayFile`).

## Schema

Each line is one object. Fields are written in this order, and fields with no value are left
out. A field outside this list is refused.

| field | required | type | meaning |
|---|---|---|---|
| `t` | yes | string | UTC, ms: `YYYY-MM-DDTHH:MM:SS.mmmZ`. Set to now when not given. |
| `stream` | yes | string | `HEAD:LABEL`, with `:INDEX` when the plan has a channel index: `rsp2:scan:3`. HEAD is the name of the radio that heard it, as the station controller's radio table names it (letters, digits and `-`, up to 16, starting with a letter); a receive recorder heads its streams with the name of the radio it records, never another radio's. LABEL is a plan label, never a frequency. |
| `src` | yes | string | `live`, `capture` or `recording` |
| `event` | yes | string | `heard`, `decoded`, `failed`, `checked`, `cue`, `follow` or `lost` |
| `waveform` | | string | `110A`, `110D`, `110B-AppC`, ... |
| `mode` | | string | the decoder's mode name: `300L`, `WID3 L`, `3200L` |
| `quality_db` | | number | the decoder's quality figure. Which quantity it is depends on `waveform` and `src`: see "Which quality" |
| `eom` | | bool | end of message seen |
| `bytes` | | integer ≥ 0 | payload bytes |
| `sha256` | | string | 8 to 16 hex characters: a prefix of the payload's sha256 |
| `result` | | string | `real`, `UNVERIFIED`, `content wrong`, `no decode` or `not checked` |
| `why` | | string | plain words, one line, at most 200 characters |
| `ref` | | string | the source and the burst: `20261123T010100Z#110A.1` (a capture's UTC start, the waveform and the burst's index among that waveform's bursts) |
| `decoder` | | string | program and commit: `m110a_rx@1a2b3c4`, `program@unknown` when the commit is not known |
| `payload_sha256` | | string | Full 64-character lowercase SHA-256 of a complete live payload, for recording correlation |
| `sample_utc` | | string | UTC of the live carrier sample, in the same millisecond format as `t` |

No field may carry a frequency: any value with a number followed by `Hz`, `kHz` or `MHz` is
refused. `ref` never uses a capture's file name, because that name carries the dial. Callsigns,
message content and schedules are never written. Payload bytes are given by length and hash
only.

### Events

- `heard`: a capture or recording opened on traffic (scanner or engine).
- `decoded`: a decoder delivered a burst's bytes.
- `failed`: a burst was found (a preamble, an acquisition, a detected burst) and not decoded.
  `why` says how far it got.
- `checked`: the content check ran on a decoded burst. `result` is its verdict.
- `cue`, `follow`, `lost`: the station's tracking of a stream.

### Which quality

`quality_db` is not one quantity. Read it with `waveform` and `src`.

| waveform | `src` | Quantity |
|---|---|---|
| 110A | `live` | Quality, weakest block: the lowest of the delivered interleaver blocks. A 75 bps burst that was decoded whole gives the figure of the whole burst |
| 110A | `capture`, `recording` | Quality, first 0.6 s: the score of the first 1,440 data symbols. Later damage does not change it |
| 110D | all | EQ SNR |
| Appendix C | all | Block SNR |

### Results

The words come from `tools/content_check.py` (`RESULTS`, `burst_result`). They are the same for
both radios.

- `real`: the 110A re-encode check verified every byte.
- `content wrong`: a checked block does not fit the signal. A live burst went to the core before
  its check: the core keeps it and marks it wrong. A recording's burst stays beside the recording,
  marked, and is not sent to the core.
- `UNVERIFIED`: decoded, but not every byte was verified. Either the check vouched for only
  part of it, could not run, or the waveform has none (110D and Appendix C have no content
  check).
- `no decode`: found, not decoded.
- `not checked`: nothing to judge, for an event that is not about one decoded burst.

### What modem_verdict writes

For each burst in a capture, `src` is `capture` and `stream` is
`rsp2:LABEL:WINDOW`. `LABEL` is `--stream-label` or `$GALE_RX_STREAM_LABEL`, default `scan`.
`WINDOW` is the sidecar's channel index. It writes:

- a burst found and not decoded: one `failed` line, with `result` `no decode`;
- a decoded 110D or Appendix C burst without a content check: one `decoded` line, with `result`
  `UNVERIFIED`;
- a decoded 110A, 110D or Appendix C burst the content check ran on: a `decoded` line (`UNVERIFIED`, before the check), then a `checked`
  line with the content check's result.

The lines are written only with `--events` or `GALE_RX_EVENTS=1`. `scripts/install_scan_unit.sh`
sets that variable in the station's `ale-engine` unit (the unit whose `--on-capture` hook runs the verdict;
`scripts/deploy_engine.sh` runs no hook on munin and sets nothing), so a test suite run in a checkout never adds lines to
that checkout's `local/` fallback. A failed write is said on stderr and never fails the verdict.

### What the live path writes

gale-rx writes these for each burst a live decoder (`tools/live_110a.py`) delivers from a far
station, with `src` `live` and `stream` `RADIO:live`. Our own transmission gets none of them
(its copy check is the controller's).

- As gale-rx takes the burst, whether or not the core takes it: a `decoded` line with `mode`
  (from Carrier Detect's rate and blocking factor), `quality_db`, `bytes`, `sha256`, `eom` and
  `result` `UNVERIFIED`. A complete burst's line also carries `payload_sha256` and `sample_utc`.
- When live-110a's content check of the burst's own audio comes in (`docs/live-110a.md`, "The
  content check"): a `checked` line with the same fields and the check's result. The words
  come from `content_check.burst_result`, as for a recording or a capture. A burst it could
  not check says why. The same result goes to the core in the burst's `status.heard` entry
  (`docs/station-controller.md`, "Heard"). The check of a live burst needs the whole burst, and
  like every check it does not find a few wrong bits.

## API

```python
from rx_events import RxEvents, SchemaError
log = RxEvents(store=None, terminal=None, fallback=None, fsync=True)  # defaults as above
log.emit(stream="ft897:net", src="recording", event="checked", waveform="110A", mode="600S",
         bytes=45, sha256="0123456789abcdef", result="real", why="content check verified every byte",
         ref="20261123T010100Z#110A.1", decoder="m110a_rx@1a2b3c4")
log.path()     # the file the next line goes to
log.close()
```

`emit` validates the event, writes it and returns it. It raises `SchemaError` (a `ValueError`)
when the event does not fit, and nothing is written. It raises `OSError` when neither the store
nor the fallback took the line. Other helpers:

- `rx_events.validate(event)` checks one event against the schema.
- `rx_events.plain(text)` makes a decoder's message fit for `why`: one line, cut to length,
  frequencies removed.

The module needs `daylog.py` and `content_check.py` beside it.

## CLI

```
rx_events.py [--store DIR] [--terminal NAME] [--fallback DIR] emit KEY=VALUE ...
rx_events.py ... emit --json '{"stream": "rsp2:scan:3", "src": "live", "event": "heard"}'
rx_events.py validate FILE ...
rx_events.py path
```

`emit` writes one event. It exits 0 when the line is written, 1 when it is not written, and 2
when the schema refuses it. `quality_db`, `bytes` and `eom` are converted from text. `validate`
prints one line per bad line and exits 1 if there is any. A C++ caller runs `emit` once per
event, with arguments, and needs no shell.
