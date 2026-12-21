# Receiver inventory and evidence limits

As of 2026-12-21, this audit covers the two example maps, archived observations and isolated replay. **Current deployment is unknown for both stations.** A mapped unit, a healthy live parent or an idle decoder on silence cannot attest to all waveforms. No station was queried. The [evidence file](../verification/receiver-evidence.json) labels each source and hashes only the local fixture build.

## From input to recording

| Station and radio | Example input and live readers | Recorder and example store | Dated evidence |
|---|---|---|---|
| Har, `draws857` | FT-857D → DRAWS/Pi → Ethernet multicast RTP L16, RTCP clock → independent live readers on the LAN. `draws-rtprecv` also supplies ALSA loopback. | With empty `audio-source`, the example `Draws857` card feeds `arecord` → `gale-rx` → FLAC + sidecar → `rx857draws`. An RTP override selects the direct multicast tap. | Dec 14 confirms direct live D and mono 48 kHz FLAC. The recorder loopback tap was inferred. |
| Gangleri, `ft897d` | FT-897D → SCU-17 USB `CODEC` → `gale-rtp-send-ft897d` (`rtp_send.py`) → multicast L16/RTCP on `lo` → independent live readers. | `audio-source = rtp:…:lo` → Modem `live_110a.py cat` → `gale-rx` → FLAC + sidecar → `rx897`. | Dec 14 identifies the local RTP tap for live D and the recorder. |
| Both, scanner | Har RSP2 input H or Gangleri RSPdx-R2 input A (both named `rsp2`) → `ale-scan` channelizer → local ALE or forwarded channel audio → `ale-engine`. | Local [ale-scan](../src/ale_scan.cpp#L949) alone makes no data recording. [ale-engine](../src/ale_engine.cpp#L912-L919) creates [DataCapture](../src/data_capture.h) only for a configured `--captures` or applicable `--service-captures` directory. It writes 8 kHz WAV and JSON. Closing a capture can queue a hook or wake the outbox. Engine placement and worker eligibility are separate decisions. | Current placement, active channels, gaps, radio table and service selections are unknown. |

Read [Har](../deploy/stations/har.map.example) and [Gangleri](../deploy/stations/gangleri.map.example) with [the radio tables](../examples/plans/) and [unit examples](../examples/scripts/units/). Both map `gale-rx.service` plus user `ale-scan` and `ale-engine` units. The effective recorder tap comes from `gale_rx.audio_source` and `recorder_argv`. Match the core's `--radio-recordings` argument to `recordings_dir`. Neither map supplies a complete local `gale-rx.conf`.

## Live waveform ownership

The unit suffix is empty on Har and `-ft897d` on Gangleri. The [Modem live parent](https://github.com/Alex-Pennington/mARScom-modem/blob/0f017ce7bb1d23cea02503db9b48a5ccb7f67623/tools/live_110a.py) and [D companion](https://github.com/Alex-Pennington/mARScom-modem/blob/0f017ce7bb1d23cea02503db9b48a5ccb7f67623/tools/live_110d.py) are staged into Station's runtime by CMake.

| Owner | Selected example arguments and evidence to check |
|---|---|
| `gale-live-110a` | `live_110a.py run --no-110d` → `Modem` launches `m110_lan --rx-in - --rx-fast`. Check advancing RTP counters, `fed_frames`, `modem_alive`, `dte_up`, CRC and queue drops. |
| AppC in the same parent | `GALE_APPC_RX` → `AppC.feed` → `appc_rx --stream-48k`. Inspect child argv and `appc-unavailable`, `appc-error`, `appc-drop` events in the interval. |
| `gale-live-110d` | `live_110d.py` → `m110d_rx --stream -v`. Verify a fresh companion status, matching group/port/interface, `--radio` and `--feed`. `Wants` does not demonstrate continued liveness. |
| Combined alternative | A parent without `--no-110d` passes `--rx-110d`. Require affirmative evidence of an inactive companion. An active sibling is a double receiver. The audit flags it and never stops processes. |
| ALE | `gale_rx` can select Link `ale-link` (2G) or the configured `ale_rlsu` path (3G). Neither the 110 parent nor the presence of ALE binaries establishes the selected service. |

Har uses the example `build/rx-bin`. Gangleri uses `build/m110-lan/bin` for the live modem and `rx-sched/bin` for AppC, D and `--check-bin-dir`. Compare each binary's digest and source revision, including the verification helpers. A common executable name is insufficient. [Modem #41](https://github.com/Alex-Pennington/mARScom-modem/pull/41) checks one feed per waveform with a combined parent and no companion. It does not provide an interlock across separately enabled units.

## Recording selection and package check

`gale_rx.worker_eligible` requires a closed sidecar, `decode = yes`, `recorded-decode-worker = yes` and either `receive.overflow_engine = true` in the service table or explicit membership in `recorded-decode-services`. `prepare_recorded_decode` stamps `decode_pending` and live observations. Selected recordings wait on the store. Others with decoding enabled use the local path. The [Dec 11 routing note](https://github.com/Alex-Pennington/greybeard-ale-public/blob/7b1393cac0d63bf0156555497b50bc73e134d196/docs/recorded-decode-worker.md#L12-L31) describes local Har and eligible Gangleri recordings on munin, including an explicit service opt-in. The example maps do not set that switch.

The [compute templates](../examples/deploy/compute/) use a per-store user timer and service. `run.sh` looks up a store and radio folder in `stores.list`, checks the mount, then runs `recorded_decode.py` with per-store scratch, index and a binary directory. The example quota is six cores and 6 GiB per service. Check aggregate capacity before adding stores.

**Packaging gap.** The [archived copy list](https://github.com/Alex-Pennington/greybeard-ale-public/blob/7b1393cac0d63bf0156555497b50bc73e134d196/scripts/deploy_recorded_decode.sh#L126-L129) includes `reencode_check.py` and four decoders but omits `modem_tx_wav`. [The 110A content check](https://github.com/Alex-Pennington/mARScom-modem/blob/0f017ce7bb1d23cea02503db9b48a5ccb7f67623/tools/content_check.py#L113-L135) requires all three of `reencode_check.py`, `m110a_rx` and `modem_tx_wav`. This file list alone cannot establish complete verification. Check the actual six-file manifest and a positive replay before any migration. The present worker's contents are unknown.

## Evidence and reproduction

- [Har, Nov 29](https://github.com/Alex-Pennington/greybeard-ale-public/blob/7b1393cac0d63bf0156555497b50bc73e134d196/docs/live-110a.md#L156-L168) recorded 60,001/60,001 packets over 600 s, 119 sender reports, zero gaps and zero modem queue drops on idle audio.
- [Dec 14 receive paths](https://github.com/Alex-Pennington/greybeard-ale-public/blob/7b1393cac0d63bf0156555497b50bc73e134d196/docs/analysis/110d-core-2026-12-14/live/live-evidence.md#L40-L49) and [paired results](https://github.com/Alex-Pennington/greybeard-ale-public/blob/7b1393cac0d63bf0156555497b50bc73e134d196/docs/analysis/110d-core-2026-12-14/live/live-evidence.md#L105-L106) report 32/33 byte matches on Gangleri and 12/32 on Har. Har's 20 differences were poor decodes. Its D7U window showed zero lost, late and resyncs, unchanged sink counters (8 underruns, 5 xruns) and reported rate adjustment from −4.8 to +19.9 ppm. These comparisons cannot isolate the tap as the cause.
- The synthetic test sends two seconds of seeded 48 kHz PCM through RTP packet handling. The independent virtual ALSA file/null input uses the original PCM with the omitted slice zeroed before any packet processing. Disabling the sender's byte swap now fails both comparisons. Both routes returned 96,000 frames, 0 samples relative lag and −13.479510 dBFS RMS. Omitting packet 50 produced one 480-frame zero fill at frame 24,000 and −13.501757 dBFS on both. This checks sample time, byte order, level and gap accounting. It measures neither physical loopback latency nor hardware clock drift or scheduler stalls.

Run from Station with sibling Modem and Link checkouts, a recent Python 3, NumPy, SciPy and alsa-lib. Use a fixture directory of built tools for the hash check.

```sh
cmake -S . -B build-inventory -DGALE_REPLAY_ONLY=ON -DBUILD_TESTING=ON
cmake --build build-inventory
ctest --test-dir build-inventory -R receiver_coverage --output-on-failure
python3 -IB verification/receiver_coverage.py --fixture-bin /path/to/fixture-bin
python3 -IB verification/receiver_audio.py build-inventory/runtime
```

`receiver_coverage.py --snapshot FILE` accepts a local fixture shaped like `fixture()` in [the tests](../verification/test_receiver_coverage.py). Use one radio and interval. The inspector reports only flags, fixed reason names and counters. Neither command contacts a station.

- Set `fresh` only for advancing status. Supply interval deltas for each active reader and the actual child arguments. Require `received` to exceed `late` for each active reader, positive parent `fed_frames`, `--rx-in -` and `--rx-fast`. The last option controls pacing. An absent or file-backed input cannot confirm a live path.
- Include the parent's gap, zero-fill, lost, late, resync, modem queue and Appendix A CRC drop counts, including measured zeros. The companion exports a sparse RTP counter map. For each active reader, an explicit `events: []` means the interval was checked and had no events. A missing event list leaves coverage unconfirmed. Count quality refusals separately from feed queue overflow or transport errors. Never include raw event reasons in the report.
- Compare effective group, numeric RTP port, interface, radio and feed. As in the wrappers, the last occurrence of a repeated option wins. Use full option names in snapshots. The inspector flags abbreviations and late packets. The inspector flags simultaneous D owners and makes no unit changes.
- The fixture binary option hashes readable files without executing them. Missing tools and present but unusable tools are reported separately. The Python checker requires read access. Each compiled worker tool requires execute access. The recorded digests describe the historical build above. Requalify the revised [strict Modem checker](https://github.com/Alex-Pennington/mARScom-modem/pull/52) with [Station #46](https://github.com/Alex-Pennington/mARScom-station/pull/46) before accepting a v3 worker.

For eventual deployment acceptance, record the UTC window, enabled/active units, sanitized effective argv and source/build hashes, per-reader counter deltas, recorder tap and sidecar gaps, wall vs sample duration, service selection, store alias, timer and destination. Preserve unknown fields. Keep host details, paths, addresses, raw logs and audio out of public evidence. Track [routing history](https://github.com/Alex-Pennington/mARScom-station/issues/19), [wall-time loss](https://github.com/Alex-Pennington/mARScom-station/issues/30) and [bench acceptance](https://github.com/Alex-Pennington/mARScom-station/issues/34) separately.
