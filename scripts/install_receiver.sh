# SPDX-License-Identifier: GPL-3.0-or-later
# shellcheck shell=bash disable=SC2154  # the variables and helpers are those of scripts/install.sh
# Stage 9 of scripts/install.sh, the SDRplay receiver, receive only: the vendor's driver, the
# scanner (ale-scan) and the engine that decodes and records (ale-engine). Sourced by install.sh.

# The station directory of the scanner and of gale-rx. It is outside $TREE, which stage 8 makes new:
# local/ here holds recordings, and nothing in this file removes or moves anything in it.
RECV=$HOME/greybeard-ale
SDR_UNIT=/etc/systemd/system/sdrplay.service
SDR_RULES=/etc/udev/rules.d/66-sdrplay.rules
SDR_PREFIX=${MARSCOM_SDR_PREFIX:-/usr/local}
# SDRplay_RSP_API-Linux-3.15.2.run. The two MARSCOM_ names are for tests with a stand-in.
SDR_SHA=${MARSCOM_SDRPLAY_SHA:-3a97ca764263bbe76fb0f2220e6408942357e8864c19e1408a6d6987af382fe3}
SDR_CMAKE=${MARSCOM_RECEIVER_CMAKE-}

receiver_preflight() {
    [[ -n $SDR_RUN || $SDR_ACCEPT == 1 ]] || return 0
    [[ -n $SDR_RUN ]] || die "--accept-sdrplay-licence needs --sdrplay-run FILE."
    ((SDR_ACCEPT)) || die "--sdrplay-run needs --accept-sdrplay-licence. Read the vendor's licence first."
    [[ -f $SDR_RUN ]] || die "The SDRplay installer file is not there."
    [[ $(sha256sum <"$SDR_RUN" | cut -d' ' -f1) == "$SDR_SHA" ]] ||
        die "The SDRplay installer file is not the pinned API 3.15.2 for Linux. Nothing was changed."
}

driver_there() {
    [[ -e $SDR_PREFIX/lib/libsdrplay_api.so ]] && systemctl cat sdrplay.service >/dev/null 2>&1
}
receiver_wanted() { [[ -n $SDR_RUN || -e $STATE/owns-receiver ]] || driver_there; }

# Extract only: the vendor's own installer, which asks about the licence, is not run.
install_driver() {
    local x=$BASE/sdrplay f
    must rm -rf "$x"
    must mkdir -p "$BASE"
    must sh "$(realpath "$SDR_RUN")" --noexec --target "$x"
    if ((!DRY)); then
        [[ -f $x/amd64/libsdrplay_api.so.3.15 && -f $x/amd64/sdrplay_apiService ]] ||
            die "The SDRplay installer does not hold the expected files."
    fi
    must sudo install -D -m 644 "$x/amd64/libsdrplay_api.so.3.15" "$SDR_PREFIX/lib/libsdrplay_api.so.3.15"
    must sudo ln -sfn libsdrplay_api.so.3.15 "$SDR_PREFIX/lib/libsdrplay_api.so.3"
    must sudo ln -sfn libsdrplay_api.so.3 "$SDR_PREFIX/lib/libsdrplay_api.so"
    must sudo /sbin/ldconfig
    for f in "$x"/inc/sdrplay_api*.h; do
        ((DRY)) || [[ -f $f ]] || continue
        must sudo install -D -m 644 "$f" "$SDR_PREFIX/include/${f##*/}"
    done
    must sudo install -D -m 755 "$x/amd64/sdrplay_apiService" /opt/sdrplay_api/sdrplay_apiService
    if [[ ! -e $SDR_UNIT ]]; then
        printf '%s\n' "[Unit]" "Description=SDRplay API service (scripts/install.sh)" "" \
            "[Service]" "ExecStart=/opt/sdrplay_api/sdrplay_apiService" "Restart=always" "RestartSec=5" "" \
            "[Install]" "WantedBy=multi-user.target" | put "$SDR_UNIT" 644
    fi
    if [[ ! -e $SDR_RULES ]]; then
        echo 'SUBSYSTEM=="usb", ENV{DEVTYPE}=="usb_device", ATTR{idVendor}=="1df7", MODE="0666"' |
            put "$SDR_RULES" 644
        # With no udev daemon the rule takes effect at the next start.
        run sudo udevadm control --reload &&
            run sudo udevadm trigger --action=add --subsystem-match=usb --attr-match=idVendor=1df7 || true
    fi
    must sudo systemctl daemon-reload
}

receiver_stamp() {
    { pin mARScom-modem; pin mARScom-link; radio_stamp; echo "$SDR_CMAKE"
      (cd "$STATION_SRC" && sha256sum CMakeLists.txt src/* scripts/*.sh examples/scripts/ale_scan_alpha.sh); } 2>/dev/null |
        sha256sum | cut -d' ' -f1
}

# The input from the values' radio table, when /etc has no table. A file that the operator changed is kept.
sdr_table() { echo "$RECV/local/sdr-table.json"; }
sdr_letter() {  # TABLE
    python3 -I "$TREE/tools/sdr_input.py" --table "$1" 2>/dev/null
}
table_wanted() {
    local letter
    [[ ! -e $TABLES/radios.json && -n $VALUES && -f $VALUES/radios.json ]] || return 1
    letter=$(sdr_letter "$VALUES/radios.json") && [[ -n $letter ]] || return 1
    printf '{"radios": [{"driver": "ale-scan", "receive": true, "transmit": false, "sdrInput": "%s"}]}\n' "$letter"
}
table_kept() {
    [[ -e $(sdr_table) && $(sha256sum <"$(sdr_table)") != "$(cat "$STATE/sdr-table.sha" 2>/dev/null)" ]]
}
table_ok() {
    local t
    t=$(table_wanted) || return 0
    table_kept || [[ $(cat "$(sdr_table)" 2>/dev/null) == "$t" ]]
}

engine_unit() {
    printf '%s\n' "[Unit]" "Description=mARScom receiver: decodes and records (scripts/install.sh)" \
        "StartLimitIntervalSec=0" "" "[Service]" "ExecStart=$RECV/scripts/ale_engine_station.sh" \
        "Restart=always" "RestartSec=10" "Nice=5" "TimeoutStopSec=60" "" "[Install]" "WantedBy=default.target"
}
scan_unit() {
    local table=()
    [[ -e $TABLES/radios.json || ! -e $(sdr_table) ]] || table=("Environment=GREYBEARD_RADIO_TABLE=$(sdr_table)")
    printf '%s\n' "[Unit]" "Description=mARScom receiver: SDR scanner, receive only (scripts/install.sh)" \
        "Wants=ale-engine.service" "After=ale-engine.service" "StartLimitIntervalSec=0" "" "[Service]" \
        "Environment=GALE_SDRPLAY_SYSTEM=1" "Environment=GALE_OVERFLOW=" "${table[@]}" \
        "ExecStart=$RECV/scripts/station_scan.sh" \
        "ExecReload=/usr/bin/python3 -I $RECV/tools/gale_ctl.py --control %t/ale-scan.sock reload-identity" \
        "Restart=always" "RestartSec=30" "TimeoutStopSec=120" "" "[Install]" "WantedBy=default.target"
}

health_args() {
    if [[ -e $USER_UNITS/ale-scan.service ]]; then
        echo "--dir $RECV/local --out $HEALTH_DIR --store $STORE --recorder ale-engine.service"
    else
        echo "--dir $TREE --out $HEALTH_DIR --store $STORE --no-scanner"
    fi
}

receiver_ok() {
    local u
    if ! receiver_wanted; then
        note "SDR receiver: not installed. It needs --sdrplay-run FILE --accept-sdrplay-licence"
        return 0
    fi
    [[ -e $STATE/owns-receiver && $(cat "$STATE/receiver.stamp" 2>/dev/null) == "$(receiver_stamp)" ]] &&
        driver_there && systemctl is-enabled -q sdrplay.service && systemctl is-active -q sdrplay.service &&
        [[ -x $RECV/build/ale-scan && -x $RECV/build/ale-engine ]] && table_ok || return 1
    for u in engine scan; do
        diff -q <("${u}_unit") "$USER_UNITS/ale-$u.service" >/dev/null 2>&1 &&
            systemctl --user is-enabled -q "ale-$u" 2>/dev/null || return 1
    done
}

work_receiver() {
    local table
    if ((!DRY)); then
        [[ -f $STATION_SRC/CMakeLists.txt && -f $TREE/tools/scan_set.py ]] ||
            die "The receiver needs the whole mARScom-station checkout and the controller's files (stage 8)."
        [[ -e $STATE/owns-receiver ]] || [[ ! -e $RECV/scripts && ! -e $RECV/build && ! -e $RECV/tools ]] ||
            die "A receiver that this script did not install is in ~/greybeard-ale. It is not changed."
    fi
    driver_there || [[ -n $SDR_RUN ]] ||
        die "The SDRplay driver is gone. Give --sdrplay-run FILE --accept-sdrplay-licence."
    record "$STATE/owns-receiver" "The SDR receiver on this computer was installed by scripts/install.sh."
    install_packages libusb-1.0-0
    driver_there || install_driver
    must sudo systemctl enable --now sdrplay.service
    # Over the old files, never removing a folder: an operator's own plan files stay.
    must mkdir -p "$RECV/local" "$RECV/scripts" "$RECV/tools" "$RECV/plans" "$RECV/build" "$USER_UNITS"
    must cp -r "$TREE/tools/." "$RECV/tools/"
    must cp -r "$TREE/plans/." "$RECV/plans/"
    must install -m 755 "$STATION_SRC/examples/scripts/ale_scan_alpha.sh" "$STATION_SRC/scripts/station_scan.sh" \
        "$STATION_SRC/scripts/ale_engine_station.sh" "$STATION_SRC/scripts/lib_store.sh" "$RECV/scripts/"
    # shellcheck disable=SC2086  # SDR_CMAKE is a test's list of options
    must cmake -S "$STATION_SRC" -B "$RECV/build" -DGALE_REPLAY_ONLY=OFF -DGALE_RTLSDR=OFF -DBUILD_TESTING=OFF \
        "-DMARSCOM_MODEM=$SRC/mARScom-modem" "-DMARSCOM_LINK=$SRC/mARScom-link" $SDR_CMAKE
    ((DRY)) || say "  The receiver build can take some minutes."
    must cmake --build "$RECV/build" -j "$(nproc)" --target ale-scan ale-engine
    if ((!DRY)) && [[ -z $SDR_CMAKE ]]; then
        grep -q libsdrplay_api <(ldd "$RECV/build/ale-scan") || die "ale-scan was built without the SDRplay driver."
    fi
    if table=$(table_wanted) && ! table_kept; then
        record "$(sdr_table)" "$table"
        ((DRY)) || sha256sum <"$(sdr_table)" >"$STATE/sdr-table.sha"
    fi
    user_unit ale-engine.service engine_unit
    user_unit ale-scan.service scan_unit
    must systemctl --user daemon-reload
    must systemctl --user enable ale-engine ale-scan
    must systemctl --user restart ale-engine
    must systemctl --user restart ale-scan
    ((DRY)) || receiver_stamp >"$STATE/receiver.stamp"
}
