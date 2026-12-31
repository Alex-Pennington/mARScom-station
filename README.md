# mARScom station

[Receive-only hardware validation](verification/HIL.md) · [Bench and simulation runner](verification/hil.py) · [ALE and engineering replay](docs/receiver-replay.md)

The station owns the receive scheduler, scanner, radio drivers, capture routing and transmit interlocks. [gale_rx](tools/gale_rx.py) arbitrates claims, tunes through the radio drivers and dispatches authorized work. [gale_key](tools/gale_key.py) checks the requesting controller, service, channel and interlocks before operating PTT. Keep one controller and one keying service per station. The modem generates waveforms, and the link layer exchanges data through the station boundary.

## Install a station

Use an x86-64 computer with Linux Mint 22.3 or Ubuntu 24.04. Read the
[requirements and operator instructions](docs/operator-setup.md) first.
In the Station release folder, sign in as the station user and run

```sh
scripts/install.sh --guided
```

The installer checks the computer and starts guided setup after installation.
Reopen **mARScom Station Setup** from the desktop menu to edit the values.
For source installation and maintenance see [install from scratch](docs/install-from-scratch.md).

## Replay build

Place [mARScom-modem](https://github.com/Alex-Pennington/mARScom-modem) and [mARScom-link](https://github.com/Alex-Pennington/mARScom-link) beside this checkout. Use the [tested revisions](https://github.com/Alex-Pennington/mARScom/blob/main/history/phases/PHASE4.md), Linux, CMake 3.20+, GCC with C++20 support and Python 3.12 with NumPy, SciPy and pyserial 3.5. Run as an ordinary user. Root can read the deliberately inaccessible file used by the retune recovery test.

```sh
cmake -S . -B build -DCMAKE_BUILD_TYPE=Release -DGALE_REPLAY_ONLY=ON \
  -DPython3_EXECUTABLE="$(command -v python3)"
cmake --build build -j4
ctest --test-dir build --output-on-failure
```

Set MARSCOM_LINK and MARSCOM_MODEM as CMake paths for other checkout layouts. CMake assembles Python modules under build/runtime/tools from the three projects. Reconfigure after changing the Python sources. The station owns plan selection, scheduling, deferral, claim handling and recovery. It uses the link project's UTC slot parser, ALE and SIS modules and the modem project's receive adapters. The link project supplies openALE. The modem supplies shared DSP and SDR model headers.

GALE_REPLAY_ONLY defaults to ON. It omits direct SDRplay and RTL-SDR device support from the native scanner. It does **not** sandbox Python tools or disable live CAT or PTT. Use the offline test commands above. Deployment helpers in scripts and tools retain legacy paths and assume a configured station. They have not been validated for deployment from this standalone checkout. No service installation is required for these tests.

## Verification and provenance

* [Station controller](docs/station-controller.md), [scheduler](docs/rx-scheduler.md), [radio setup](docs/radio-install.md), [tuner](docs/ldg-tuner.md) and [keying](docs/gale-tx.md) describe the original runtime. References to the full tree use the assembled integration workspace.
* [Synthetic replay](verification/replay.json) records three independent inputs and paired timings. [Test results](verification/suites.csv) count the recorded integration runs. ClaimRecovery, StepsOnScreen and WwvHold label three shards of the 150 controller cases. A CAT timing case initially saw one short visit and passed three separate reruns. The integration script runs the suites sequentially.
* [Release verification](https://github.com/Alex-Pennington/mARScom/blob/main/history/phases/verify-phase4.sh) stages the complete compatibility pair, tests the contracts and can build and run the longer suites. Use this path for tests that need cross-project fixtures.
* Extracted from [Greybeard 9e790b61](https://github.com/Alex-Pennington/greybeard-ale-public/tree/9e790b613d5d88330b50681082e6b70f83ca57d8). The implementation files retain their original paths and bytes. The two status privacy tests validate the known ARQ timeout separately from frequency checks. The build adds isolated routing scratch space and schedule boundary tests. See [GPLv3](LICENSE).

See the [hardware-line unkey and watchdog correction](docs/m8-dummy-load.md) before bench work.
