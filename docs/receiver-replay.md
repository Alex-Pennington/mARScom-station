# Passive receiver replay

**Decision for [index #16](https://github.com/Alex-Pennington/mARScom/issues/16).** Keep the zero-offset live choice explicit until station CPU and acquisition latency are measured. Require a separate passive BW0 pass for any archive advertised as covering 3G. The current five-pass v3 proposal covers 2G ALE. Label 3G **unassessed** when that pass is absent. Keep the engineering decoder as a known-payload bench check, with the operational verdict suite applied to the same derived audio for comparison.

These are synthetic file and loopback tests on x86-64, run 2026-12-21. No physical receiver, on-air transmission, fleet host, conformance score or installed binary is represented. [Build and fixture evidence](../verification/receiver-replay.json) includes SHA-256 digests, the actual word slots, timing errors, FEC counts, recovered offsets, cue counts, waveform results and program identities.

## 2G comparison

Each target sent two TO and two TIS words. Positions 1–4 refer to their individual time slots. The scanner also listens 5 kHz above the target. A second, stronger signal occupies that channel in the adjacent case.

| Input | `ale-link` at 8 and 48 kHz | Local scanner | Station engine | Overflow engine | Archive hard | Archive soft |
|---|---|---|---|---|---|---|
| Clean, nominal 26 dB | 4 | 4 | 4 | 4 | 4 | 4 |
| Weak, nominal −3 dB | 4 | 4 | 4 | 4 | 4 | 4 |
| +125 Hz, defaults | **0** | **0** | 4 | 4 | 4 | 4 |
| +125 Hz, same nine offsets | 4 | 4 | 4 | 4 | 4 | 4 |
| Adjacent, target / neighbor | 4 / 4 | 4 / 4 | 4 / 4 | 4 / 4 | 4 / 4 | 4 / 4 |
| 180 ms zero fill in word 2 | 1, 3, 4 | 1, 3, 4 | 1, 3, 4 | 1, 3, 4 | 1, 3, 4 | **all four** |

The +125 Hz miss follows the offset list. The default local search and link controller use 0 Hz. The engines and `ale-rx` default to 0, ±125, ±250, ±375 and ±500 Hz. A second run with that list passed to the local scanner and link recovered all four words at +125 Hz. Changing the search can change CPU demand and response timing. The tests leave deployed defaults untouched.

- **Source and timing.** Link [`make_ale_wav`](https://github.com/Alex-Pennington/mARScom-link/blob/576207b3f7216e993b61c14a666503f24869d431/tests/make_ale_wav.cpp) generates one seeded call (16, neighbor 17). The stated SNR is its nominal input in 3 kHz. The test renders USB into a five-second 80 kS/s CS16 visit, with the target +10 kHz from center. The gap zeros 1.48–1.66 s and leaves the sample clock intact. The WAV sidecar carries the same interval shifted by the measured 5.35 ms channel delay. This models missing audio within a visit, excluding retune or restart behavior.
- **Same audio.** [`ale-scan`](../src/ale_scan.cpp) receives the I/Q in replay mode. [The probe](../verification/receiver_probe.cpp) runs the same [`gale::Channel`](https://github.com/Alex-Pennington/mARScom-modem/blob/0f017ce7bb1d23cea02503db9b48a5ccb7f67623/src/channelizer.h#L185) on identical 20 ms blocks. Its 8 kHz mono S16 output feeds the link and archive comparisons. The 48 kHz copy uses polyphase interpolation.
- **Link.** [`Manager.start_modem`](https://github.com/Alex-Pennington/mARScom-link/blob/576207b3f7216e993b61c14a666503f24869d431/tools/ale_ctl.py#L697-L728) normally supplies 48 kHz. [`ale-link`](https://github.com/Alex-Pennington/mARScom-link/blob/576207b3f7216e993b61c14a666503f24869d431/src/ale_link.cpp#L702-L722) uses `Decimator` and [`al::Rx`](https://github.com/Alex-Pennington/mARScom-link/blob/576207b3f7216e993b61c14a666503f24869d431/src/ale_link.h#L338), which admits the first valid branch in a half-word window. Compare actual verbose CLI words, offsets and FEC with the callback measured on 10 ms blocks. The CLI wall clock is unsuitable for accelerated replay.
- **Scanner.** The local and [engine](../src/ale_engine.cpp) readers use Link [`AleReceiver`](https://github.com/Alex-Pennington/mARScom-link/blob/576207b3f7216e993b61c14a666503f24869d431/src/ale_receiver.h#L39). The two engines run on loopback. One is the primary. In the other run a reserved, unlistened primary port forces the real `--overflow-engine` path. Each received all 40,000 channel samples. Engine tags, service, window and dial are checked. The two placements gave identical words, timing, offsets and FEC.
- **Cues and squelch.** The scanner's [`call_to_own` and `Ring`](../src/scan_cue.h) reprocess the original emitted lines for the synthetic target. Two TO events coalesced to one cue, one surviving TO also yielded one, a missed call yielded none. No neighbor cue or duplicate slot appeared. The test reads no controller socket. `--scan-squelch` applies only to the CAT audio test path. It gates stage-1 detection and the resulting hold. The test used a file, an inert CAT stub and a full four-second dwell. Off and 6 dB produced the same target word sequences as local scanning across all five fixtures. Short dwell, hold latency and real noise still need bench measurements.
- **Archive.** For both hard and soft, [`ale-rx`](https://github.com/Alex-Pennington/mARScom-link/blob/576207b3f7216e993b61c14a666503f24869d431/src/ale_rx.cpp) and [the v3 candidate](https://github.com/Alex-Pennington/mARScom-station/pull/46) produced identical word tuples. The original recorder looked forward 392 ms from the reported word end. This incorrectly marked the first hard word, which ended at 1.408125 s before the gap began at 1.48535 s. The corrected 3,136-sample lookback marks zero hard words and one soft word crossing the gap (`gap_words` in hard, soft order). Hard and soft are separate observations. Count a word in the same channel/time slot once when comparing results.
- **Limits.** Match each 24-bit word to the nearest generator slot before checking its bits. Fail on a repeated, reversed, wrong or unexpected slot, an incorrect channel or offset, or end error over 35 ms. The 20 ms scanner and 10 ms link blocks and 8 ms symbol timing motivate a bound far below the 196 ms half-word. The largest error here was 23 ms. The probe subtracts 5.35 ms channel delay and, for 48 kHz, 1 ms link decimator delay. Scanner timestamps already include the channel correction. These are sample times, excluding transport latency.

## 3G coverage

The live [`ale_rlsu.py`](https://github.com/Alex-Pennington/mARScom-link/blob/576207b3f7216e993b61c14a666503f24869d431/tools/ale_rlsu.py#L429-L451) path runs `ale3g-decode --bw0-stream RATE --bw0-levels`. Only the decoder was invoked here. A generated RLSU handshake produced one matching CRC-8 frame in file mode, 8 kHz streaming and the 48 kHz live decoder invocation. All gave 0.20–0.81 s within 10 ms. A two-copy 8 kHz stream preserved both frames with one second of silence between fixtures. Four seconds of silence yielded none.

On the identical WAV, v3 completed all five passes with **zero decodes**. A service requiring 3G should get a new profile ID with a required passive stream pass, executable hash, sample times, CRC outcome, frame count and a separate archive artifact. Its validator must reject missing or failed passes. Keep `ale_rlsu`, reply scheduling, `--tx-dir`, SIS, PTT and live event sockets outside the worker. This test neither extends v3 nor demonstrates other 3G waveforms.

## Engineering SDR comparison

[The pinned `air_decode`](https://github.com/Alex-Pennington/mARScom-station/blob/eba03e7939d728743445ab71b3e2110d23060ec0/tools/eng_direct.py#L1616) and [the candidate](../tools/eng_direct.py) each received identical synthetic CS16, seeded with a known payload. The sidecar uses [`rsp2-record` defaults](../src/rsp2_record.h), 2 MS/s and tuner 10 kHz above dial. `capture_audio` checks sample loss, unsized gaps, clip counts and overloads. `demod_usb` shifts and filters to 8 kHz. `write_audio` normalizes the peak to −3 dBFS. The comparison passes the resulting `air.wav` to all five v3 receivers. Only the pinned engineering module was swapped. Both used the same staged dependencies.

| Mode | I/Q frames | Source bytes recovered | Engineering comparison | v3 verdict |
|---|---|---|---|---|
| 600S | 9,610,000 | 25 | 0 bit errors, EOM | `real` |
| C3200S | 7,405,000 | 27 | 0 bit errors, EOM | `UNVERIFIED` |
| D3S | 8,440,000 | 24 | 0 bit errors, EOM | `UNVERIFIED` |

The two engineering versions produced identical normalized WAV digests. Both rejected injected loss, unsized gaps and overloads. Each archive recovered one exact payload. Only 110A ran a separate content check. Appendix C and D retain modem-quality evidence. Engineering uses a known expected payload and a single-transmission D reader. It cannot replace full multi-burst archive qualification. These fixtures exercise neither hardware gain nor station clock accuracy.

## Reproduce

Use an isolated Linux build with Python 3.12, NumPy, SciPy, pyserial, ALSA support and a C++17 compiler. The reported run used GCC 14.2.0, Station `33268199`, [Link `576207b3`](https://github.com/Alex-Pennington/mARScom-link/tree/576207b3f7216e993b61c14a666503f24869d431), [Modem `0f017ce7`](https://github.com/Alex-Pennington/mARScom-modem/tree/0f017ce7bb1d23cea02503db9b48a5ccb7f67623) and a separate replay runtime built from [Station `2a5b6272`](https://github.com/Alex-Pennington/mARScom-station/tree/2a5b627269ab1edf4ef1ad4a2e6c90fce444e1f5) (#46). [The index pins](https://github.com/Alex-Pennington/mARScom/blob/32b5744675a047e9ed4ce37c9f120998c302e6e2/station-pins.txt) supply `eba03e79` for the engineering comparison. The hashes identify this build. Library or compiler changes can change the seeded audio or binary digests.

A second run used the Modem integration build at `a5ab69c0` and a disposable assembly of Station #44 (`63d54fbc`), #45 (`a6a5f9da`), #46 (`2a5b6272` relative to `f99de7c7`) and #48 (`077eef00`). The queue from #47 is separate from the decoder runtime. Every measured outcome and fixture digest matched. The profile digest and three executable hashes changed. `integration_repeat` records those differences. These fixtures are separate from Modem #2's paired conformance lines.

From this checkout, place the sibling projects and a separate checkout of #46 beside it. Use a fresh build directory. The profile and modules are read from the supplied replay runtime.

```sh
set -eu
L=../mARScom-link
M=../mARScom-modem
B=build-comparison
mkdir -m 700 "$B"
mkdir "$B/bin"
cmake -S . -B "$B/station" -DGALE_REPLAY_ONLY=ON -DCMAKE_BUILD_TYPE=Release
cmake --build "$B/station" --target ale-scan ale-engine
cmake -S ../station46 -B "$B/profile" -DGALE_REPLAY_ONLY=ON -DCMAKE_BUILD_TYPE=Release
cmake -S "$L" -B "$B/link" -DCMAKE_BUILD_TYPE=Release
cmake --build "$B/link" --target ale-link ale-rx ale3g-gen ale3g-decode make_ale_wav
cmake -S "$M" -B "$B/appc" -DCMAKE_BUILD_TYPE=Release
cmake --build "$B/appc" --target appc_rx appc_tx
cmake -S "$M/third_party/m110-modem" -B "$B/modem" -DCMAKE_BUILD_TYPE=Release
cmake --build "$B/modem" --target m110a_rx m110d_rx m110d_tx modem_tx_wav
cp "$B/station/ale-scan" "$B/station/ale-engine" "$B/bin/"
for name in ale-link ale-rx ale3g-gen ale3g-decode make_ale_wav
do
    cp "$B/link/$name" "$B/bin/"
done
cp "$B/appc/appc_rx" "$B/appc/appc_tx" "$B/bin/"
for name in m110a_rx m110d_rx m110d_tx modem_tx_wav
do
    cp "$B/modem/bin/$name" "$B/bin/"
done
cp "$M/third_party/m110-modem/test/rx/reencode_check.py" "$B/bin/"
git show eba03e7939d728743445ab71b3e2110d23060ec0:tools/eng_direct.py > "$B/eng_pinned.py"
c++ -std=c++17 -O2 -Isrc -I"$L/src" -I"$M/src" -I"$L/third_party/openALE/include" \
  verification/receiver_probe.cpp "$B/link/libopenale_rx.a" -pthread -o "$B/probe"
python3 -IB verification/receiver_replay.py --bin "$B/bin" --probe "$B/probe" \
  --runtime "$B/profile/runtime" --pinned-eng "$B/eng_pinned.py" > "$B/results.json"
```

The probe contains no link controller. The `ale-link` subprocess has a non-addressed test identity, ignores group calls, binds only an ephemeral loopback control port and writes into a captured pipe. Any reply bytes, sent frames or active links fail the run. All scanner and engineering inputs are generated in temporary directories. Never pass a station directory as a build or runtime.

### Optional local publication check

The same comparison can exercise [Station #47 at `1232510f`](https://github.com/Alex-Pennington/mARScom-station/tree/1232510f370351f960e93630b0688ed5bf606166/verification) from a separate checkout. This imports its prototype code. Supply only a reviewed copy. All ten jobs use fresh temporary ledgers, local stores and generated fixtures. No FIFO or Ansible connection is involved.

```sh
python3 -IB verification/receiver_replay.py --bin "$B/bin" --probe "$B/probe" \
  --runtime "$B/profile/runtime" --pinned-eng "$B/eng_pinned.py" \
  --queue-dir ../station47/verification > "$B/queued.json" 2> "$B/queued.log"
cmp "$B/results.json" "$B/queued.json"
test "$(grep '^verified publication ' "$B/queued.log" | sort -u | wc -l)" -eq 10
```

The six 2G channels (including the neighbor), one BW0 recording and three engineering WAVs go through claim, export, replay, publication and a second acknowledgment. Check that the exported identity, preserved inputs, returned receipt and published files match byte for byte. A retry must leave exactly one committed result. The log identifies the queue module and each job. The measurement JSON should be identical with and without this option on the same build. This check cannot qualify a target mount or a worker's resource budget.
