#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
# Start of user unit ale-scan on a station (scripts/install.sh stage 9). Waits for the selected
# receiver, then becomes the scanner's launcher. A receiver that is not there is
# a normal case: it is taken up when it is plugged in.
set -u
usb=${MARSCOM_SYSFS_USB:-/sys/bus/usb/devices}
rtl_present() {
    local dir
    for dir in "$usb"/*; do
        grep -qsx 0bda "$dir/idVendor" && grep -qsxE '2832|2838' "$dir/idProduct" && return 0
    done
    return 1
}
if [[ ${1-} == --rtl-present ]]; then rtl_present; exit $?; fi
if [[ ${GALE_RTLSDR:-0} == 1 ]]; then
    radio=RTL-SDR
    there() { rtl_present; }
    set -- --source rtlsdr --no-wwv "$@"
else
    radio=SDRplay
    there() { grep -qsx 1df7 "$usb"/*/idVendor; }
fi
if ! there; then
    echo "station_scan: no $radio receiver; waiting for one"
    until there; do sleep 10; done
fi
exec "$(dirname "$0")/ale_scan_alpha.sh" "$@"
