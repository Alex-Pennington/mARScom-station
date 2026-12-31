# SPDX-License-Identifier: GPL-3.0-or-later
# shellcheck shell=bash disable=SC2154  # the variables and helpers are those of scripts/install.sh
# Stage 9 of scripts/install.sh, the modem programs (docs/install-from-scratch.md): 110A, 110B
# Appendix C, 110D, ALE and the content check of recordings, built from the pins of mARScom-modem
# and mARScom-link that stage 3 fetches. On a station with its radio side it also names ale-link in
# gale-rx.conf, on a transmitter on this computer by USB it installs the RTP sender and the live
# decoders, and on a transmitter on a Raspberry Pi the live decoders only. Both get the STANAG 5066
# node's settings and the Appendix A transmitter (installed, not enabled). Sourced by install.sh.
# Nothing here keys: no unit of this file talks CAT or PTT, and gale-key is never started, stopped
# or restarted. The MELPe source is not in this repository: with --melpe-source DIR the operator's
# own copy is built.

MODEM_LIB=$HOME/.local/lib/greybeard-ale         # tools/gale_tx.py: LIB
RXLIB=$MODEM_LIB/rx-sched                        # tools/gale_rx.py: LIB; bin-dir is RXLIB/bin
MODEM_BUILD=$BASE/modems-build
MODEM_RECIPE=3                                   # raise it when this file builds or places differently
M110_BINS=(m110a_rx m110d_rx m110d_tx m110a_tx modem_tx_wav m110_lan)
APPC_BINS=(appc_rx appc_tx)
LINK_BINS=(ale-rx ale-link s5066-node ale3g-gen ale3g-decode)  # tools/rlsu_leg.py takes ale3g-* beside ale-link
# The content check: reencode_check.py (110A), reencode_serial.py (110D and App. C), and their transmitters.
CHECK_SCRIPTS=(reencode_check.py reencode_serial.py)
ENGINE_FILES=(m110a_rx m110d_rx appc_rx modem_tx_wav m110d_tx appc_tx)  # scripts/ale_engine_station.sh: ~/greybeard-ale/bin
RTP_SOURCE=rtp:239.192.85.9:5008:lo              # docs/station-controller.md, "The recorder on a stream"
LIVE_SOCKET=/run/gale-rx/live.sock
LIVE_UNITS=(gale-rtp-send gale-live-110a gale-live-110d)
RTP_ENV=/etc/draws-station/rtp.env               # the Pi's receive stream (scripts/station_radio.py)
SYSTEM_UNITS=/etc/systemd/system

# Every program file, as installed.
modem_files() {
    local f
    for f in "${M110_BINS[@]}" "${APPC_BINS[@]}" "${LINK_BINS[@]}" m110a_tx_file; do
        [[ $f == m110a_tx ]] || echo "$RXLIB/bin/$f"
    done
    for f in "${CHECK_SCRIPTS[@]}"; do echo "$RXLIB/bin/$f"; done
    printf '%s\n' "$MODEM_LIB/m110a_tx_file" "$MODEM_LIB/m110a-build/bin/m110a_tx"
    for f in "${ENGINE_FILES[@]}" "${CHECK_SCRIPTS[@]}"; do echo "$RECV/bin/$f"; done
}
modem_stamp() { echo "$MODEM_RECIPE $(pin mARScom-modem) $(pin mARScom-link)"; }
programs_ok() {
    local f
    [[ $(cat "$STATE/modems.pins" 2>/dev/null) == "$(modem_stamp)" && -f $RXLIB/BUILD.json ]] || return 1
    while read -r f; do
        [[ -f $f && ($f == *.py || -x $f) ]] || return 1
    done < <(modem_files)
}

build_programs() {
    local modem=$SRC/mARScom-modem link=$SRC/mARScom-link f jobs
    jobs=$(nproc)
    ((DRY)) || { at_pin mARScom-modem && at_pin mARScom-link; } || die "The sources are not there. Run stage 3 first."
    ((DRY)) || say "  Builds the modem programs (110A, 110B App. C, 110D, ALE). This can take a long time."
    must rm -rf "$MODEM_BUILD"
    # nice 19: a station that receives keeps receiving while this runs.
    must cmake -S "$modem/third_party/m110-modem" -B "$MODEM_BUILD/m110" -DCMAKE_BUILD_TYPE=Release
    must nice -n 19 cmake --build "$MODEM_BUILD/m110" -j "$jobs" --target "${M110_BINS[@]}"
    must cmake -S "$modem/tools/m110a_tx" -B "$MODEM_BUILD/tx" -DCMAKE_BUILD_TYPE=Release
    must nice -n 19 cmake --build "$MODEM_BUILD/tx" -j "$jobs" --target m110a_tx_file
    must cmake -S "$modem" -B "$MODEM_BUILD/appc" -DCMAKE_BUILD_TYPE=Release -DBUILD_TESTING=OFF
    must nice -n 19 cmake --build "$MODEM_BUILD/appc" -j "$jobs" --target "${APPC_BINS[@]}"
    must cmake -S "$link" -B "$MODEM_BUILD/link" -DCMAKE_BUILD_TYPE=Release -DBUILD_TESTING=OFF "-DMARSCOM_MODEM=$modem"
    must nice -n 19 cmake --build "$MODEM_BUILD/link" -j "$jobs" --target "${LINK_BINS[@]}"
    must install -d "$RXLIB/bin" "$MODEM_LIB/m110a-build/bin" "$RECV/bin"
    for f in "${M110_BINS[@]}"; do
        [[ $f == m110a_tx ]] || must install -m 755 "$MODEM_BUILD/m110/bin/$f" "$RXLIB/bin/$f"
    done
    must install -m 755 "$MODEM_BUILD/m110/bin/m110a_tx" "$MODEM_LIB/m110a-build/bin/m110a_tx"
    must install -m 755 "$MODEM_BUILD/tx/m110a_tx_file" "$RXLIB/bin/m110a_tx_file"
    must install -m 755 "$MODEM_BUILD/tx/m110a_tx_file" "$MODEM_LIB/m110a_tx_file"
    for f in "${APPC_BINS[@]}"; do must install -m 755 "$MODEM_BUILD/appc/$f" "$RXLIB/bin/$f"; done
    for f in "${LINK_BINS[@]}"; do must install -m 755 "$MODEM_BUILD/link/$f" "$RXLIB/bin/$f"; done
    for f in "${CHECK_SCRIPTS[@]}"; do must install -m 644 "$modem/third_party/m110-modem/test/rx/$f" "$RXLIB/bin/$f"; done
    for f in "${ENGINE_FILES[@]}"; do must install -m 755 "$RXLIB/bin/$f" "$RECV/bin/$f"; done
    for f in "${CHECK_SCRIPTS[@]}"; do must install -m 644 "$RXLIB/bin/$f" "$RECV/bin/$f"; done
    # content_check.py reads what these scripts print. Each copy that stage 8 or 9 made takes the same
    # commit here too, so that "--stage 9" alone does not leave an old reader beside a new script.
    for f in "$TREE/tools" "$RXLIB" "$RECV/tools"; do
        [[ ! -f $f/content_check.py ]] || must install -m 644 "$modem/tools/content_check.py" "$f/content_check.py"
    done
    # gale-rx names the programs' versions from this file.
    record "$RXLIB/BUILD.json" "{\"repo_commit\": \"$(pin mARScom-modem)\", \"repo_source\": \"pin\", \"modem_commit\": \"$(pin mARScom-modem)\", \"modem_source\": \"pin\", \"link_commit\": \"$(pin mARScom-link)\"}"
    must rm -rf "$MODEM_BUILD"
    record "$STATE/modems.pins" "$(modem_stamp)"
}

# ---- A station with its radio side ----

radio_station() { [[ -e $STATE/radio-side.done ]] && ! no_radio_conf; }

# The value of a key of gale-rx.conf, read as gale-rx reads it (the last line wins).
rx_value() {
    awk -v key="$1" '{ sub(/#.*/, ""); i = index($0, "="); if (!i) next
        k = tolower(substr($0, 1, i - 1)); gsub(/[ \t\r]/, "", k)
        v = substr($0, i + 1); gsub(/^[ \t]+|[ \t\r]+$/, "", v); if (k == key) last = v }
        END { print last }' "$RX_CONF" 2>/dev/null
}

# The name of the one transmitter of this driver and ptt; nothing when there is none.
radio_row() {  # DRIVER PTT
    python3 -I -c 'import json, re, sys
rows = [r for r in json.load(open(sys.argv[1]))["radios"]
        if r.get("driver") == sys.argv[2] and r.get("ptt") == sys.argv[3] and r.get("transmit")]
if len(rows) == 1 and re.fullmatch(r"[A-Za-z0-9_-]{1,32}", str(rows[0].get("radio"))):
    print(rows[0]["radio"])' "$TABLES/radios.json" "$@" 2>/dev/null
}
usb_radio() { radio_row gale-rx gale-key; }    # on this computer by USB
pi_radio() { radio_row draws-unit draws-send; }  # on a Raspberry Pi, the radio head
on_pi() { [[ -z $(usb_radio) && -n $(pi_radio) ]]; }
# The radio head's stream as the live decoders' options, from draws-rtp's file, read by gale-rx's own rules
# (tools/gale_rx.py rtp_env_source). With no RTP_IFACE the kernel picks the interface, as for draws-rtp recv.
pi_stream() {
    local source group port iface
    source=$(python3 -IB -c 'import sys
sys.path.insert(0, sys.argv[1])
import gale_rx
print(gale_rx.rtp_env_source(sys.argv[2]))' "$TREE/tools" "$RTP_ENV" 2>/dev/null)
    [[ $source == rtp:* ]] || return 1
    IFS=: read -r _ group port iface <<<"$source"
    echo "--group $group --port $port${iface:+ --iface $iface}"
}
# A sender or a live decoder that was installed by hand under another name: two would be two receivers.
other_live_units() {
    local f
    for f in "$SYSTEM_UNITS"/gale-rtp-send-*.service "$SYSTEM_UNITS"/gale-live-110[ad]-*.service; do
        [[ ! -e $f ]] || return 0
    done
    for f in "${LIVE_UNITS[@]}"; do
        [[ ! -e $SYSTEM_UNITS/$f.service ]] || grep -q '^# Made by scripts/install.sh' "$SYSTEM_UNITS/$f.service" || return 0
    done
    return 1
}
# The receive chain of a USB transmitter: the recorder, ale-link and the live decoders read one stream.
# It is not installed over a source that the operator set, or over units of another install.
stream_wanted() {
    local source channels
    radio_station && [[ -n $(usb_radio) && -z $(rx_value ale-audio-source) ]] && ! other_live_units || return 1
    source=$(rx_value audio-source) channels=$(rx_value channels)
    [[ (-z $source || $source == "$RTP_SOURCE") && (-z $channels || $channels == 1) ]]
}

# The live decoders of a radio on a Pi join its stream beside draws-rtp recv: no sender here, and the
# recorder keeps its own source.
pi_wanted() { radio_station && on_pi && ! other_live_units; }
live_wanted() { stream_wanted || pi_wanted; }
# The units of this file that this station runs.
live_units() {
    if on_pi; then printf '%s\n' gale-live-110a gale-live-110d; else printf '%s\n' "${LIVE_UNITS[@]}"; fi
}

# ---- The STANAG 5066 node on the radio ----
# gale-rx runs s5066-node beside ale-link (STANAG 5066 Edition 3: the SIS of Annex A, the C_PDUs of Annex B, the
# D_PDUs and ARQ of Annex C). With s5066-air = radio each of its transmissions goes to the Appendix A transmitter:
# m110_lan transmit-only, the TCP data socket of MIL-STD-188-110D Appendix A, waveform MIL-STD-188-110 110A 600S.
# It writes audio to a RAM file and nothing else; gale-rx orders the key as for any other send.

APPA_UNIT=gale-appa-tx
APPA_MARK='# Made by scripts/install.sh, stage 9.'
# A transmitter installed by hand: two would hold one port.
other_appa_units() {
    local f
    for f in "$SYSTEM_UNITS/$APPA_UNIT"-*.service; do
        [[ ! -e $f ]] || return 0
    done
    [[ -e $SYSTEM_UNITS/$APPA_UNIT.service ]] && ! grep -qx "$APPA_MARK" "$SYSTEM_UNITS/$APPA_UNIT.service"
}
appa_wanted() { radio_station && [[ -n $(usb_radio)$(pi_radio) ]] && ! other_appa_units; }
# The spool is in RAM: the station's RAM outbox where it has one, else the unit's own folder under /run.
appa_spool() {
    local spool
    spool=$(rx_value appa-tx-spool)
    if [[ -n $spool ]]; then echo "$spool"
    elif [[ -e $SYSTEM_UNITS/run-greybeard-tx.mount ]]; then echo /run/greybeard/tx/appa-tx/spool.wav
    else echo "/run/$APPA_UNIT/spool.wav"; fi
}
appa_unit() {
    local radio spool feed port
    if on_pi; then radio=$(pi_radio); else radio=$(usb_radio); fi
    spool=$(appa_spool)
    feed=$(rx_value live-socket)
    port=$(rx_value appa-tx)
    port=${port##*:}
    printf '%s\n' "$APPA_MARK" "[Unit]" \
        "Description=mARScom Appendix A transmitter, 110A 600S, for gale-rx (audio only; it keys nothing)" \
        "Before=gale-rx.service"
    [[ $spool != /run/greybeard/tx/* ]] || echo "RequiresMountsFor=/run/greybeard/tx"
    printf '%s\n' "" "[Service]" "User=$(id -un)" "Group=$(id -gn)" "UMask=0077" "Environment=HOME=$HOME" \
        "NoNewPrivileges=yes"
    [[ $spool != "/run/$APPA_UNIT/"* ]] || printf '%s\n' "RuntimeDirectory=$APPA_UNIT" "RuntimeDirectoryMode=0700"
    printf '%s\n' "ExecStart=/usr/bin/python3 -I $TREE/tools/appa_tx.py serve --modem $RXLIB/bin/m110_lan --activity-feed ${feed:-$LIVE_SOCKET} $radio --port ${port:-3400} --spool $spool" \
        "Restart=on-failure" "RestartSec=5" "" "[Install]" "WantedBy=multi-user.target"
}
appa_stamp() {
    { modem_stamp; cat "$TREE/tools/appa_tx.py" "$TREE/tools/live_110a.py"; } 2>/dev/null | sha256sum | cut -d' ' -f1
}
appa_ok() {
    appa_wanted || return 0
    [[ $(cat "$STATE/appa.stamp" 2>/dev/null) == "$(appa_stamp)" ]] &&
        diff -q <(appa_unit) "$SYSTEM_UNITS/$APPA_UNIT.service" >/dev/null 2>&1
}
# Installed, never enabled and never started, as gale-key is: the operator enables it with gale-key. One that
# the operator runs takes new program files.
work_appa() {
    appa_ok && return 0
    appa_unit | put "$SYSTEM_UNITS/$APPA_UNIT.service" 644
    must sudo systemctl daemon-reload
    must sudo systemctl try-restart "$APPA_UNIT"
    ((DRY)) || appa_stamp >"$STATE/appa.stamp"
}
# For stage 10: the unit is exactly this file's, with no drop-in.
appa_unit_ours() {
    diff -q <(appa_unit) "$SYSTEM_UNITS/$APPA_UNIT.service" >/dev/null 2>&1 &&
        [[ -z $(systemctl show "$APPA_UNIT" -p DropInPaths --value) ]]
}

# ---- MELPe voice, from the operator's own source (--melpe-source DIR) ----
# tools/gale_voice.py takes the library from the folder it runs in: the controller's tree, or the folder of a
# transmitter on this computer by USB. The source is private and is never copied: it is built out of its folder.

MELPE_NAME=libgale_melpe_stream.so
MELPE_LIB=$RXLIB/$MELPE_NAME
melpe_stamp() {
    (cd "$MELPE_SRC" && find . -type f ! -path './.git/*' -print0 | LC_ALL=C sort -z | xargs -0 sha256sum) 2>/dev/null |
        sha256sum | cut -d' ' -f1
}
melpe_built() { [[ -z $MELPE_SRC ]] || [[ -f $MELPE_LIB && $(cat "$STATE/melpe.stamp" 2>/dev/null) == "$(melpe_stamp)" ]]; }
melpe_ok() {
    melpe_built || return 1
    if [[ ! -f $MELPE_LIB ]]; then
        note "MELPe voice: no library (--melpe-source DIR was not given): the MELPe voice profiles are absent"
        return 0
    fi
    [[ ! -d $TREE/tools ]] || cmp -s "$MELPE_LIB" "$TREE/tools/$MELPE_NAME"
}
work_melpe() {
    local build=$BASE/melpe-build
    if ! melpe_built; then
        say "  Builds the MELPe voice library from the operator's own source."
        must rm -rf "$build"
        must cmake -S "$MELPE_SRC" -B "$build" -DCMAKE_BUILD_TYPE=Release -DCMAKE_C_FLAGS=-w
        must nice -n 19 cmake --build "$build" -j "$(nproc)" --target gale_melpe_stream
        must install -D -m 755 "$build/$MELPE_NAME" "$MELPE_LIB"
        must rm -rf "$build"
        ((DRY)) || melpe_stamp >"$STATE/melpe.stamp"
        restart_rx try-restart
    fi
    ((DRY)) || [[ -f $MELPE_LIB && -d $TREE/tools ]] || return 0
    must install -m 755 "$MELPE_LIB" "$TREE/tools/$MELPE_NAME"
}

# KEY VALUE lines that this station needs in gale-rx.conf.
rx_wanted() {
    radio_station || return 0
    echo "ale-link $RXLIB/bin/ale-link"
    ! stream_wanted || echo "audio-source $RTP_SOURCE"
    ! live_wanted || echo "live-socket $LIVE_SOCKET"
    if appa_wanted; then
        echo "s5066-node $RXLIB/bin/s5066-node"
        echo "s5066-air radio"
        echo "appa-tx-spool $(appa_spool)"
    fi
    # A decode waits while the scanner trails its radio by more than 30 s (tools/gale_rx.py, Scheduler.defer);
    # ale-scan writes its lag to this file.
    if receiver_wanted; then
        echo "defer-lag-s 30"
        echo "scanner-lag-file /run/user/$(id -u)/ale-scan.lag.json"
    fi
}
rx_missing() {
    local key value
    while read -r key value; do
        [[ -n $(rx_value "$key") ]] || echo "$key $value"
    done < <(rx_wanted)
}
# Added only where absent, under the lock on the file's directory (docs/station-controller.md,
# "The lock on gale-rx.conf"). A value of the operator is never changed.
add_rx_settings() {
    local key value
    if ((DRY)); then
        while read -r key value; do would "add to $RX_CONF: $key = $value"; done < <(rx_missing)
        return 0
    fi
    exec 8<"$GALE_DATA" || die "Cannot open the folder of gale-rx.conf."
    flock -w 10 8 || die "gale-rx.conf is locked by another installer. Run again."
    cp -p "$RX_CONF" "$RX_CONF.new" || die "Cannot write $RX_CONF.new"
    [[ -z $(tail -c 1 "$RX_CONF.new") ]] || echo >>"$RX_CONF.new"
    while read -r key value; do
        log "add to $RX_CONF: $key"
        printf '%s = %s\n' "$key" "$value" >>"$RX_CONF.new" || die "Cannot write $RX_CONF.new"
    done < <(rx_missing)
    mv "$RX_CONF.new" "$RX_CONF" || die "Cannot write $RX_CONF"
    exec 8<&-
}

# ---- The sender and the live decoders (examples/scripts/units/gale-rtp-send*, gale-live-*) ----

# Card and group as the controller's unit has them (tools/radio_install.py writes both).
rx_unit_value() { sed -n "s/^$1=//p" "$RX_UNIT" 2>/dev/null | tail -n 1; }
live_unit() {  # NAME
    local radio card group out stream run feed after="gale-rtp-send.service gale-rx.service" wants=''
    if on_pi; then
        [[ $1 != gale-rtp-send ]] || return 1
        radio=$(pi_radio)
        stream=$(pi_stream) || return 1
        after="network-online.target gale-rx.service draws-rtprecv.service" wants=network-online.target
    else
        radio=$(usb_radio)
        stream="--group 239.192.85.9 --port 5008 --iface lo"
    fi
    feed=$(rx_value live-socket)
    feed=${feed:-$LIVE_SOCKET}
    card=$(rx_unit_value 'Environment=GALE_RX_AUDIO_CARD')
    [[ -n $card ]] || card=$(rx_value audio-card)
    group=$(rx_unit_value SupplementaryGroups)
    out=$HOME/.local/share/greybeard-ale/private/live-110a/$radio
    printf '%s\n' "# Made by scripts/install.sh, stage 9." "[Unit]"
    case $1 in
        gale-rtp-send) printf '%s\n' "Description=mARScom radio receive audio as RTP, capture only" \
            "After=sound.target" "Before=gale-rx.service" ;;
        gale-live-110a) printf '%s\n' "Description=mARScom live 110A and 110B App. C decoder" "After=$after" ;;
        gale-live-110d) printf '%s\n' "Description=mARScom live 110D decoder" "After=$after" ;;
    esac
    [[ -z $wants ]] || echo "Wants=$wants"
    printf '%s\n' "StartLimitIntervalSec=0" "" "[Service]" "User=$(id -un)" "Group=$(id -gn)" "UMask=0077" \
        "RuntimeDirectory=$1" "RuntimeDirectoryMode=0700" "NoNewPrivileges=yes"
    case $1 in
        gale-rtp-send)
            [[ -z $group ]] || echo "SupplementaryGroups=$group"
            run="$TREE/tools/rtp_send.py --card ${card:-CODEC} --group 239.192.85.9 --port 5008 --iface lo --ttl 0 --status /run/$1/status.json" ;;
        gale-live-110a)
            echo "Environment=GALE_APPC_RX=$RXLIB/bin/appc_rx"
            run="$TREE/tools/live_110a.py run --no-110d --modem $RXLIB/bin/m110_lan --out-dir $out $stream --status /run/$1/status.json --feed $feed --radio $radio --check-bin-dir $RXLIB/bin" ;;
        gale-live-110d)
            run="$TREE/tools/live_110d.py --modem $RXLIB/bin/m110d_rx $stream --status /run/$1/status.json --feed $feed --radio $radio" ;;
    esac
    printf '%s\n' "ExecStart=/usr/bin/python3 -I $run" "Restart=always" "RestartSec=10" "Nice=-5" "" \
        "[Install]" "WantedBy=multi-user.target"
}
live_stamp() {
    { modem_stamp; cat "$TREE/tools/rtp_send.py" "$TREE/tools/live_110a.py" "$TREE/tools/live_110d.py"; } 2>/dev/null |
        sha256sum | cut -d' ' -f1
}
live_units_ok() {
    local u
    live_wanted || return 0
    [[ $(cat "$STATE/live.stamp" 2>/dev/null) == "$(live_stamp)" ]] || return 1
    for u in $(live_units); do
        diff -q <(live_unit "$u") "$SYSTEM_UNITS/$u.service" >/dev/null 2>&1 && systemctl is-enabled -q "$u" || return 1
    done
}
# For stage 10: UNIT is one of this file's units, exactly as written here, with no drop-in. It captures
# or decodes; it has no CAT, no PTT and no path to gale-key's orders.
receive_only_unit() {  # NAME.service
    local u=${1%.service}
    # Not a pipe into grep -q: it ends at its first match, and printf then fails.
    grep -qxF "$u" <<<"$(live_units)" && diff -q <(live_unit "$u") "$SYSTEM_UNITS/$u.service" >/dev/null 2>&1 &&
        [[ -z $(systemctl show "$u" -p DropInPaths --value) ]]
}

# ---- Check and work ----

# Programs, then what a station with its radio side needs.
modems_ok() {
    radio_station && other_live_units &&
        note "the RTP sender and live decoders here were installed another way: not changed"
    programs_ok || return 1
    radio_station || return 0
    [[ $(cat "$STATE/modems.radio" 2>/dev/null) == "$(modem_stamp)" && -z $(rx_missing) ]] && live_units_ok && appa_ok
}
work_modems() {
    local u built=0 changed=0 fresh radio
    if ! programs_ok; then
        build_programs
        built=1
        # The receiver's engine looks for the programs at its start only.
        ! systemctl --user is-active -q ale-engine 2>/dev/null || must systemctl --user try-restart ale-engine
    fi
    radio_station || return 0
    need_sudo "The receive programs of the radio side need sudo."
    if ((!DRY)) && pi_wanted && ! pi_stream >/dev/null; then
        die "$RTP_ENV gives no receive stream for the live decoders: RTP_DEST must be a multicast group, RTP_PORT a port and RTP_IFACE an interface name or empty."
    fi
    fresh=$(modem_stamp)
    if [[ -n $(rx_missing) ]]; then
        add_rx_settings
        changed=1
    fi
    # ale-link is the controller's child: a new one is taken at the controller's next start.
    [[ $(cat "$STATE/modems.radio" 2>/dev/null) == "$fresh" ]] || changed=1
    if ((changed || built)); then
        restart_rx try-restart  # it lets the sound card go before the sender takes it
    fi
    record "$STATE/modems.radio" "$fresh"
    if appa_wanted; then work_appa; fi
    if ! live_units_ok; then
        for u in $(live_units); do live_unit "$u" | put "$SYSTEM_UNITS/$u.service" 644; done
        if on_pi; then radio=$(pi_radio); else radio=$(usb_radio); fi
        must install -d -m 700 "$HOME/.local/share/greybeard-ale/private/live-110a/$radio"
        must sudo systemctl daemon-reload
        for u in $(live_units); do
            must sudo systemctl enable "$u"
            must sudo systemctl restart "$u"
        done
        ((DRY)) || live_stamp >"$STATE/live.stamp"
    fi
    return 0
}
