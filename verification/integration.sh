#!/bin/sh
# SPDX-License-Identifier: GPL-3.0-or-later
# Run sequentially to avoid contention between timing-sensitive fake devices.
set -eu
pair=$(CDPATH='' cd "$1" && pwd)
export GALE_TEST_BUILD=$(CDPATH='' cd "$2" && pwd)
export GALE_ALE_SCAN="$GALE_TEST_BUILD/ale-scan"
export OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1
python3 -IB -c 'import serial, numpy, scipy'
for suite in services channels radio_drivers radio_frontend radio_head frontend_set \
    audio_setup step0_keyed ldg_tuner ldg_tuner_protocol station_devices wwv_timecode \
    gps_pps_firmware controller_layers gale_rx_controller gale_key cat_audio; do
    echo "Running test_$suite"
    python3 -IB "$pair/tests/test_$suite.py"
done
