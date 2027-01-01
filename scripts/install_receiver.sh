# SPDX-License-Identifier: GPL-3.0-or-later
# shellcheck shell=bash disable=SC2154  # the variables and helpers are those of scripts/install.sh
# Stage 9 of scripts/install.sh, the SDRplay or RTL-SDR receiver, receive only: the vendor's driver, the
# scanner (ale-scan), the engine that decodes and records (ale-engine), the LQA database writer
# (ale-lqa) and the catch-up of the store's fallback (ale-catchup). Sourced by install.sh.

# The station directory of the scanner and of gale-rx. It is outside $TREE, which stage 8 makes new:
# local/ here holds recordings, and nothing in this file removes or moves anything in it.
RECV=$HOME/greybeard-ale
SDR_UNIT=/etc/systemd/system/sdrplay.service
SDR_RULES=/etc/udev/rules.d/66-sdrplay.rules
SDR_PREFIX=${MARSCOM_SDR_PREFIX:-/usr/local}
SDR_CMAKE=${MARSCOM_RECEIVER_CMAKE-}

# The driver packages are shared. Only the two rules we created may be removed.
RTL_BLOCK=/etc/modprobe.d/marscom-rtl-sdr.conf
RTL_USB=/etc/udev/rules.d/72-marscom-rtl-sdr.rules
rtl_block() { printf '%s\n' 'blacklist dvb_usb_rtl28xxu' 'blacklist rtl2832_sdr'; }
rtl_usb() {
    local product
    for product in 2832 2838; do
        printf 'SUBSYSTEM=="usb", ENV{DEVTYPE}=="usb_device", ATTR{idVendor}=="0bda", ATTR{idProduct}=="%s", OWNER="%s", MODE="0660"\n' "$product" "$(id -u)"
    done
}
rtl_files() {
    local units=() u f
    while read -r u f; do units+=("$USER_UNITS/$u"); done < <(receiver_units)
    must python3 -I "$STATION_SRC/scripts/rtl_files.py" "$1" "$STATE" "$RECV" "$TREE" "${2:-.}" "${units[@]}"
}
rtl_check_rule() {
    [[ ! -L $1 ]] && { [[ ! -e $1 ]] || cmp -s "$1" <("$2"); } || die "Keep the existing $1. Resolve the conflict first."
}
rtl_rule() {
    [[ ! -e $1 ]] || return 0
    "$2" | put "$1" 644 || die "Cannot install $1"
    record "$STATE/owns-${1##*/}" "$("$2")"
}
rtl_setup() {
    rtl_check_rule "$RTL_BLOCK" rtl_block
    rtl_check_rule "$RTL_USB" rtl_usb
    rtl_files before
    record "$STATE/owns-receiver" rtlsdr
    install_packages librtlsdr-dev librtlsdr0 rtl-sdr
    rtl_rule "$RTL_BLOCK" rtl_block
    rtl_rule "$RTL_USB" rtl_usb
    must sudo udevadm control --reload-rules
    local product
    for product in 2832 2838; do
        must sudo udevadm trigger --action=add --subsystem-match=usb --attr-match=idVendor=0bda --attr-match=idProduct="$product"
    done
    say "  RTL-SDR: --source rtlsdr, amateur plan hfn-rtlsdr. Replug a dongle already held by the TV driver."
}
receiver_driver_ok() {
    if ((RTL)); then
        cmp -s "$RTL_BLOCK" <(rtl_block) && cmp -s "$RTL_USB" <(rtl_usb) &&
            [[ -f $RECV/scripts/rtlsdr.enabled && -f $STATE/rtl-files.json && -x $RECV/scripts/station_scan.sh && -f $RECV/plans/amateur/hfn-rtlsdr ]] &&
            grep -q 'librtlsdr.* => /' <(ldd "$RECV/build/ale-scan" 2>/dev/null)
    else
        driver_there && systemctl is-enabled -q sdrplay.service && systemctl is-active -q sdrplay.service
    fi
}
rtl_remove() {
    local u f file marker refresh=0 verified=0
    if ((DRY)); then would "stop RTL-SDR units and remove unchanged installer-owned files and rules"; return; fi
    rtl_files validate
    if [[ -f $STATE/installed.record ]] && cmp -s "$STATE/installed.record" <(installed_record); then verified=1; fi
    if [[ -f $USER_UNITS/marscom-health.service ]] && cmp -s "$USER_UNITS/marscom-health.service" <(health_service); then refresh=1; fi
    while read -r u f; do
        [[ -f $USER_UNITS/$u ]] || continue
        cmp -s "$USER_UNITS/$u" <("$f") || die "Receiver unit $u changed. Keeping the receiver."
    done < <(receiver_units)
    [[ ! -f $USER_UNITS/ale-catchup.timer ]] || must systemctl --user disable --now ale-catchup.timer
    [[ ! -f $USER_UNITS/ale-catchup.service ]] || must systemctl --user stop ale-catchup.service
    for u in ale-scan.service ale-engine.service ale-lqa.service; do
        [[ ! -f $USER_UNITS/$u ]] || must systemctl --user disable --now "$u"
    done
    rtl_files remove
    for file in "$RTL_BLOCK" "$RTL_USB"; do
        marker=$STATE/owns-${file##*/}
        [[ -f $marker ]] || continue
        if [[ ! -L $file ]] && cmp -s "$file" "$marker"; then must sudo rm -- "$file"; fi
        must rm -- "$marker"
    done
    must sudo udevadm control --reload-rules
    must rm -f "$STATE/receiver.stamp" "$STATE/owns-receiver"
    must rm -f "$STATE/rtl-files.json" "$STATE/rtl-before.json" "$STATE/rtl-no-files"
    if ((refresh)); then
        user_unit marscom-health.service health_service
    fi
    must systemctl --user daemon-reload
    if ((verified)); then RTL=0 save_record; fi
    say "RTL-SDR removed. Shared packages and recordings kept. Replug the dongle to reset USB access."
}

driver_there() {
    [[ -e $SDR_PREFIX/lib/libsdrplay_api.so ]] && systemctl cat sdrplay.service >/dev/null 2>&1
}
receiver_wanted() { ((${RTL:-0})) || [[ -n $SDR_RUN || -e $STATE/owns-receiver ]] || driver_there; }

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
    { pin mARScom-modem; pin mARScom-link; radio_stamp; echo "$SDR_CMAKE $RTL"
      (cd "$STATION_SRC" && sha256sum CMakeLists.txt src/* scripts/*.sh scripts/station_values.py examples/scripts/ale_scan_alpha.sh); } 2>/dev/null |
        sha256sum | cut -d' ' -f1
}

# The input from the values' radio table, when /etc has no table. A file that the operator changed is kept.
sdr_table() { echo "$RECV/local/sdr-table.json"; }
sdr_letter() {  # TABLE
    python3 -I "$TREE/tools/sdr_input.py" --table "$1" 2>/dev/null
}
table_wanted() {
    ((RTL == 0)) || return 1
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
    if ((${RTL:-0})); then
        table=("Environment=GALE_RTLSDR=1")
    else
        [[ -e $TABLES/radios.json || ! -e $(sdr_table) ]] || table=("Environment=GREYBEARD_RADIO_TABLE=$(sdr_table)")
    fi
    printf '%s\n' "[Unit]" "Description=mARScom receiver: SDR scanner, receive only (scripts/install.sh)" \
        "Wants=ale-engine.service" "After=ale-engine.service" "StartLimitIntervalSec=0" "" "[Service]" \
        "Environment=GALE_SDRPLAY_SYSTEM=1" "Environment=GALE_OVERFLOW=" "${table[@]}" \
        "Environment=GALE_SCAN_LAG_FILE=%t/ale-scan.lag.json" \
        "ExecStart=$RECV/scripts/station_scan.sh" \
        "ExecReload=/usr/bin/python3 -I $RECV/tools/gale_ctl.py --control %t/ale-scan.sock reload-identity" \
        "Restart=always" "RestartSec=30" "TimeoutStopSec=120" "" "[Install]" "WantedBy=default.target"
}

# The link-quality database, per service, in each service's store folder (the core reads it there).
lqa_unit() {
    printf '%s\n' "[Unit]" "Description=mARScom LQA database: follows the word log (scripts/install.sh)" "" \
        "[Service]" "ExecStart=$RECV/scripts/ale_records_station.sh lqa" "StandardOutput=null" \
        "Restart=on-failure" "RestartSec=30" "Nice=10" "" "[Install]" "WantedBy=default.target"
}
# While the store is down, words and captures go to local/fallback. The engine and the scanner move them at their
# start only; this moves them while they run. The core reads the store alone.
catchup_unit() {
    printf '%s\n' "[Unit]" "Description=mARScom catch-up of the fallback into the records folder (scripts/install.sh)" "" \
        "[Service]" "Type=oneshot" "ExecStart=$RECV/scripts/ale_catchup_station.sh" "StandardOutput=null" \
        "Nice=10" "IOSchedulingClass=idle"
}
catchup_timer() {
    printf '%s\n' "[Unit]" "Description=mARScom catch-up every 10 min" "" \
        "[Timer]" "OnCalendar=*:0/10" "AccuracySec=60s" "" "[Install]" "WantedBy=timers.target"
}
receiver_units() {  # UNIT FUNCTION
    printf '%s\n' "ale-engine.service engine_unit" "ale-scan.service scan_unit" "ale-lqa.service lqa_unit" \
        "ale-catchup.service catchup_unit" "ale-catchup.timer catchup_timer"
}

health_args() {
    if [[ -e $USER_UNITS/ale-scan.service ]]; then
        echo "--dir $RECV/local --out $HEALTH_DIR --store $STORE --recorder ale-engine.service"
    else
        echo "--dir $TREE --out $HEALTH_DIR --store $STORE --no-scanner"
    fi
}

receiver_ok() {
    local u f
    if ! receiver_wanted; then
        note "SDR receiver: not installed. Use --rtlsdr or --sdrplay-run FILE --accept-sdrplay-licence"
        return 0
    fi
    [[ -e $STATE/owns-receiver && $(cat "$STATE/receiver.stamp" 2>/dev/null) == "$(receiver_stamp)" ]] &&
        receiver_driver_ok &&
        [[ -x $RECV/build/ale-scan && -x $RECV/build/ale-engine ]] && table_ok || return 1
    while read -r u f; do
        diff -q <("$f") "$USER_UNITS/$u" >/dev/null 2>&1 || return 1
    done < <(receiver_units)
    for u in ale-engine ale-scan ale-lqa ale-catchup.timer; do
        systemctl --user is-enabled -q "$u" 2>/dev/null || return 1
    done
    systemctl --user is-active -q ale-catchup.timer && core_setting_there terminal-dir
}

receiver_available() {
    [[ ! -e $STATE/owns-receiver ]] || return 0
    [[ ! -e $RECV/scripts && ! -e $RECV/build ]] || return 1
    [[ -e $RECV/tools ]] || return 0
    # Running the installed Python tools can leave bytecode after receiver removal.
    [[ -d $RECV/tools && ! -L $RECV/tools && $(ls -A "$RECV/tools") == __pycache__ &&
       -d $RECV/tools/__pycache__ && ! -L $RECV/tools/__pycache__ ]]
}

work_receiver() {
    if ((!DRY)); then
        [[ -f $STATION_SRC/CMakeLists.txt && -f $TREE/tools/scan_set.py ]] ||
            die "The receiver needs the whole mARScom-station checkout and the controller's files (stage 8)."
        receiver_available ||
            die "A receiver that this script did not install is in ~/greybeard-ale. It is not changed."
    fi
    local flags=(-DGALE_RTLSDR=OFF)
    if ((RTL)); then
        rtl_setup
        flags=(-DGALE_RTLSDR=ON -DGALE_REQUIRE_RTLSDR=ON -DGALE_SDRPLAY=OFF)
    else
        driver_there || [[ -n $SDR_RUN ]] ||
            die "The SDRplay driver is gone. Give --sdrplay-run FILE --accept-sdrplay-licence."
        record "$STATE/owns-receiver" "The SDR receiver on this computer was installed by scripts/install.sh."
        install_packages libusb-1.0-0
        driver_there || install_driver
        must sudo systemctl enable --now sdrplay.service
    fi
    # Inventory even a partial build so a failed compilation can be retried or removed.
    receiver_files "${flags[@]}" || exit $?
    # The core reads each service's words, captures and LQA database under this folder. An operator's value is kept.
    core_setting terminal-dir "$(terminal_dir)"
    must systemctl --user daemon-reload
    must systemctl --user enable ale-engine ale-scan ale-lqa ale-catchup.timer
    must systemctl --user restart ale-engine
    must systemctl --user restart ale-scan
    must systemctl --user restart ale-lqa
    must systemctl --user restart ale-catchup.timer
    ((DRY)) || receiver_stamp >"$STATE/receiver.stamp"
}

rtl_finish_build() {
    local rc=0
    (rtl_files after "$1") || rc=$?
    must rm -rf -- "$1"
    ((rc == 0)) || exit "$rc"
}

receiver_files() (
    local table u f build=$RECV/build
    if ((RTL && !DRY)); then
        # Never infer ownership from files appearing in a shared build tree.
        build=$(mktemp -d "$STATE/rtl-build.XXXXXXXX") || die "Cannot create RTL build directory."
        trap 'rtl_finish_build "$build"' EXIT
    fi
    # Over the old files, never removing a folder: an operator's own plan files stay.
    must mkdir -p "$RECV/local" "$RECV/scripts" "$RECV/tools" "$RECV/plans" "$RECV/build" "$USER_UNITS"
    must cp -r "$TREE/tools/." "$RECV/tools/"
    must cp -r "$TREE/plans/." "$RECV/plans/"
    must install -m 755 "$STATION_SRC/examples/scripts/ale_scan_alpha.sh" "$STATION_SRC/scripts/station_scan.sh" \
        "$STATION_SRC/scripts/ale_engine_station.sh" "$STATION_SRC/scripts/lib_store.sh" \
        "$STATION_SRC/scripts/ale_records_station.sh" "$STATION_SRC/scripts/ale_catchup_station.sh" "$RECV/scripts/"
    # Imported by programs in $RECV/tools (prekey_check.py, through fresh_station.py).
    must install -m 644 "$STATION_SRC/scripts/station_values.py" "$RECV/scripts/"
    if ((RTL)); then
        # Stage 9 may run alone with an older stage 8 tree.
        must install -m 755 "$STATION_SRC/tools/scan_set.py" "$RECV/tools/"
    fi
    # shellcheck disable=SC2086  # SDR_CMAKE is a test's list of options
    must cmake -S "$STATION_SRC" -B "$build" -DGALE_REPLAY_ONLY=OFF "$@" -DBUILD_TESTING=OFF \
        "-DMARSCOM_MODEM=$SRC/mARScom-modem" "-DMARSCOM_LINK=$SRC/mARScom-link" $SDR_CMAKE
    ((DRY)) || say "  The receiver build can take a long time."
    must cmake --build "$build" -j "$(nproc)" --target ale-scan ale-engine
    if ((RTL && !DRY)); then
        must install -m 755 "$build/ale-scan" "$build/ale-engine" "$RECV/build/"
    fi
    if ((!DRY)) && [[ -z $SDR_CMAKE ]]; then
        if ((RTL)); then
            grep -q 'librtlsdr.* => /' <(ldd "$RECV/build/ale-scan") || die "ale-scan was built without librtlsdr."
        else
            grep -q libsdrplay_api <(ldd "$RECV/build/ale-scan") || die "ale-scan was built without the SDRplay driver."
        fi
    fi
    if table=$(table_wanted) && ! table_kept; then
        record "$(sdr_table)" "$table"
        ((DRY)) || sha256sum <"$(sdr_table)" >"$STATE/sdr-table.sha"
    fi
    if ((RTL && !DRY)); then
        # Retain the generator output until the inventory has been written.
        record "$build/rtlsdr.enabled" rtlsdr
        must install -m 644 "$build/rtlsdr.enabled" "$RECV/scripts/"
        while read -r u f; do
            "$f" >"$build/$u" || die "Cannot generate $u"
            must install -m 644 "$build/$u" "$USER_UNITS/"
        done < <(receiver_units)
    else
        while read -r u f; do user_unit "$u" "$f"; done < <(receiver_units)
    fi
)
