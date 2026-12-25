#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
# Start of user unit ale-scan on a station (scripts/install.sh stage 9). Waits for an SDRplay
# receiver (USB vendor 1df7), then becomes the scanner's launcher. A receiver that is not there is
# a normal case: it is taken up when it is plugged in.
set -u
usb=${MARSCOM_SYSFS_USB:-/sys/bus/usb/devices}
there() { grep -qsx 1df7 "$usb"/*/idVendor; }
if ! there; then
    echo "station_scan: no SDRplay receiver; waiting for one"
    until there; do sleep 10; done
fi
exec "$(dirname "$0")/ale_scan_alpha.sh" "$@"
