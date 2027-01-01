# SPDX-License-Identifier: GPL-3.0-or-later
# shellcheck shell=bash disable=SC2154  # the variables and helpers are those of scripts/install.sh
# scripts/install.sh --fresh (docs/install-from-scratch.md, "A fresh run"): remove what the installation built and
# build every program again from source. Sourced by install.sh. The order: refuse (exit 2, no change), download
# everything (a failure ends here, exit 2), note what must be held, stop, set the core's database aside, remove, then
# the stages, then the proof.
#
# Keying: nothing here keys, orders a transmission, writes a step marker or grants an ALE answer. gale-key and its
# approver are not stopped. Where they run, they are restarted (try-restart) after the stages so that they run the
# new code. A running gale-key left its port at B0, so its re-open raises no line (tools/gale_key.py, PttPort.open).
# A keying unit that was not running is not started, and one that was not enabled is not left enabled. The DUMMY LOAD
# step of tools/fresh_station.py, after this, enables and starts them.

FRESH_PY=$STATION_SRC/scripts/fresh_records.py
FRESH_DOC=$STATION_SRC/docs/install-programs.md
FRESH_BASELINE=$STATE/fresh.records
FRESH_UNITS=$STATE/fresh.units      # what ran and what was enabled, until a run ends
FRESH_TX=$STATE/fresh.tx
FRESH_PROGRAMS=$STATE/fresh-programs.record
FRESH_DL=$BASE/download            # what this run downloaded; the removal keeps it, each run makes it new
FRESH_NEED_KB=5242880
ENG_MARKER=/run/greybeard-eng/active
CORE_BUILD=${XDG_CACHE_HOME:-$HOME/.cache}/$CORE_APP/build  # packaging/install.sh of the core
FRESH_BEGUN=0 FRESH_START=0
# In the order of the stop: the controller first, so that nothing is ordered after it.
FRESH_SYSTEM=(gale-rx.service gale-live-110a.service gale-live-110d.service gale-rtp-send.service
              gale-appa-tx.service)  # the Appendix A transmitter writes audio only: it keys nothing
FRESH_USER=(marscom-health.timer greybeard-health.timer ale-catchup.timer ale-lqa.service ale-scan.service
            ale-engine.service gps-pps.service ldg-tuner.service appliance-core.service)
FRESH_SCREEN=gale-kiosk.service
FRESH_KEYERS=(gale-key-approver.service gale-key.service)

fresh_py() { python3 -IB "$FRESH_PY" "$@"; }
# Exit 2: nothing of the installation was changed.
refuse() {
    echo "REFUSED: $* Nothing was changed." >&2
    exit 2
}

# No SDRplay driver on the computer and no file of it given: what to get, and the command of this run with the file.
refuse_no_driver() {
    local a cmd
    cmd=$(printf '%q' "$0")
    for a in "${ARGS[@]}"; do [[ $a == --accept-sdrplay-licence ]] || cmd+=" $(printf '%q' "$a")"; done
    cat >&2 <<EOF
REFUSED: The receiver programs cannot be built: the SDRplay driver is not installed. Nothing was changed.
Get the file SDRplay_RSP_API-Linux-3.15.2.run from SDRplay, the maker: https://www.sdrplay.com/api/
It is the installer of the SDRplay API, version 3.15.2, for Linux. Read its licence.
Then start the setup again with this command. Put the path of your file in place of FILE:
  $cmd --sdrplay-run FILE --accept-sdrplay-licence
EOF
    exit 2
}

# The controller's own answer: a send or a keyed radio. No answer is not a transmission.
controller_sends() {
    python3 -I -c 'import json, socket, sys
def ask(cmd):
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(10)
        s.connect(sys.argv[1])
        s.sendall(json.dumps({"cmd": cmd}).encode() + b"\n")
        return json.loads(s.makefile().readline())
try:
    busy = "send" in (ask("cpu_activity").get("active") or [])
    busy = busy or any(r.get("radioKeyed") for r in ask("status").get("radios") or [] if isinstance(r, dict))
except (OSError, ValueError, AttributeError):
    busy = False
sys.exit(0 if busy else 1)' "$CTL" 2>/dev/null
}

fresh_busy() {
    local u state
    [[ ! -e $ENG_MARKER ]] || refuse "A test is in progress: the engineering take-over is active."
    for u in gale-roundtrip.service gale-roundtrip-preflight.service; do
        state=$(systemctl is-active "$u" 2>/dev/null)
        [[ $state != active && $state != activating && $state != reloading ]] || refuse "A test is in progress: $u runs."
    done
    [[ ! -e $RECV/local/scan-services-test ]] || refuse "A test is in progress: a test service is installed."
    ! pgrep -f 'python3[0-9.]* .*tools/[A-Za-z0-9_]+_leg\.py' >/dev/null || refuse "A test is in progress: a test leg runs."
    state=$(tx_state) || refuse "The transmit state cannot be read, so a transmission cannot be ruled out."
    ! grep -qx keyed <<<"$state" || refuse "A transmission is in progress: something is keyed, or an order to key runs."
    ! systemctl is-active -q gale-rx || ! controller_sends || refuse "A transmission is in progress: the controller sends."
}

# The pins of the index, read before the first change. The run then builds that very commit.
pins_try() {  # pins_try FOLDER REF
    download_try git -C "$1" fetch -q --depth=1 "$GIT_BASE/mARScom.git" "$2" && return 0
    network_fault "$GIT_APT_NET" "$DOWNLOAD_OUT" || { rm -rf "$1"; refuse "The pins cannot be read."; }
    return 1
}
fresh_pins() {
    local ref=${MARSCOM_INDEX_REF:-main} at r
    if ((DRY)); then
        [[ $ref =~ ^[0-9a-f]{40}$ ]] || git ls-remote --exit-code "$GIT_BASE/mARScom.git" "$ref" >/dev/null 2>&1 ||
            refuse "The pins cannot be read: the index does not answer."
        would "compare the version of this folder with the version list of the index"
        return 0
    fi
    at=$STATE/fresh-index
    rm -rf "$at"
    # A clean computer: stage 2 installs git, stage 3 reads the pins, and then this folder is compared.
    # shellcheck disable=SC2034  # install.sh reads it
    command -v git >/dev/null || { VERSION_LATE=1; return 0; }
    git init -q "$at" || refuse "The pins cannot be read."
    retry "the version list" pins_try "$at" "$ref" ||
        { rm -rf "$at"; refuse "The internet connection broke. The download of the version list did not finish. You can start the setup again."; }
    git -C "$at" checkout -q --detach FETCH_HEAD || { rm -rf "$at"; refuse "The pins cannot be read."; }
    for r in "${REPOS[@]}"; do
        awk -v r="$r" '$1 == r && $2 ~ /^[0-9a-f]+$/ && length($2) == 40 {found = 1} END {exit !found}' \
            "$at/station-pins.txt" 2>/dev/null || { rm -rf "$at"; refuse "The pins cannot be read: no pin of $r."; }
    done
    [[ -f $at/station-files.txt && -f $at/download-source.sh ]] || { rm -rf "$at"; refuse "The pins cannot be read."; }
    # shellcheck disable=SC2034  # version_check of install.sh reads it
    VERSION_SKIP=$(other_files "$at/station-files.txt")
    version_check "$(listed_station "$at/station-pins.txt")"  # this folder and the list are of one version
    MARSCOM_INDEX_REF=$(git -C "$at" rev-parse HEAD)
    export MARSCOM_INDEX_REF
    rm -rf "$at"
}

fresh_plan() {
    local p u
    echo "Plan of a fresh run:"
    echo "  first downloads the sources, the npm packages and any missing packages; if that fails, it stops there"
    echo "  keeps: /srv/greybeard-store, recordings, the operator's tables and settings, gale-key's state and markers"
    echo "  stops: ${FRESH_SYSTEM[*]} $FRESH_SCREEN ${FRESH_USER[*]} (where they run)"
    echo "  moves the core's database into core-backups/<UTC>-fresh, with a verified copy; a new one is set up"
    while read -r p; do [[ ! -e $p ]] || echo "  removes ${p/#$HOME/\~}"; done < <(fresh_removals)
    echo "  builds from source: core, cli, web screen, controller tree, modem, link, ale-engine, ale-scan"
    if ((RTL)); then echo "  rebuilds the RTL-SDR scanner with librtlsdr"; else echo "  keeps the SDRplay driver and the packages"; fi
    for u in "${FRESH_KEYERS[@]}"; do
        ! systemctl is-active -q "$u" || echo "  restarts $u (it runs now)"
    done
    echo "Dry run: nothing was changed."
}

# Every path that a fresh run removes. Nothing here is a record, a table, a setting or a state.
fresh_removals() {
    printf '%s\n' "$SRC" "$CORE" "$WEB" "$TREE" "$MODEM_BUILD" "$CORE_BUILD" "$BASE/npm-cache"
    [[ -e $STATE/owns-core ]] || return 0
    printf '%s\n' "$BIN/appliance-core" "$BIN/appliance-cli" "$HOME/.local/share/appliance-core" \
        "$HOME/.local/share/doc/$CORE_APP"
    modem_files
    printf '%s\n' "$RXLIB/BUILD.json"
    [[ ! -e $STATE/owns-receiver ]] || printf '%s\n' "$RECV/build"
    printf '%s\n' "$STATE"/{core.pins,web.pin,modems.pins,modems.radio,live.stamp,appa.stamp,melpe.stamp,receiver.stamp,radio.stamp,restart-needed}
    # A radio on a Pi: this computer's side is installed again from the new sources.
    [[ ! -e $STATE/radio-head || -z $VALUES ]] || ! station_py "$RADIO_PY" head "$VALUES" "$STATE" "$TREE" >/dev/null 2>&1 ||
        printf '%s\n' "$STATE/radio-side.done"
}

# All refusals. A dry run prints the plan and ends here.
fresh_preflight() {
    local r db_kb=0 db
    [[ -z $ONLY && $TO == 10 ]] || refuse "--fresh runs all stages: not with --stage or --to."
    ((!VERIFY && !UNDO)) || refuse "--fresh goes with neither --verify nor --undo-quiet."
    [[ -n $VALUES ]] || refuse "--fresh needs --station-files DIR."
    [[ $STATION_SRC == "$OWN" && -f $FRESH_PY && -f $FRESH_DOC ]] ||
        refuse "--fresh needs the whole mARScom-station checkout, not the script alone."
    [[ $(realpath "$OWN")/ != "$(realpath -m "$BASE")"/* ]] || refuse "This checkout is one that --fresh removes."
    ((EUID != 0)) || refuse "Do not run this script as root."
    sudo -n true 2>/dev/null || refuse "--fresh asks nothing: sudo must run without a password."
    (check_0) || refuse "The preflight of stage 0 failed (above)."
    (($(df -Pk "$HOME" | awk 'NR==2 {print $4}') >= FRESH_NEED_KB)) || refuse "Less than 5 GB is free in the home folder."
    db=$(fresh_db)
    [[ ! -d $db ]] || db_kb=$(du -sk "$db" | cut -f1)
    (($(df -Pk "$HOME" | awk 'NR==2 {print $4}') >= FRESH_NEED_KB + 2 * db_kb)) ||
        refuse "There is no room for a copy of the core's database."
    [[ -e $STATE/owns-radio || ! -e $RX_UNIT ]] || refuse "A controller that this script did not install is here."
    ((RTL)) || driver_there || [[ -n $SDR_RUN ]] || refuse_no_driver
    receiver_available ||
        refuse "A receiver that this script did not install is in ~/greybeard-ale."
    for r in "$SRC"/*/; do
        # --no-optional-locks: a plain status writes the index, and a refused run changes nothing.
        [[ ! -d $r.git ]] || [[ -z $(git --no-optional-locks -C "$r" status --porcelain -uno 2>/dev/null) ]] ||
            refuse "A fetched source has local changes."
    done
    fresh_busy
    if ((DRY)); then
        fresh_pins
        fresh_plan
        exit 0
    fi
    mkdir -p "$STATE" || refuse "Cannot make $STATE."
    exec 9>"$STATE/fresh.lock" && flock -n 9 || refuse "Another fresh run is in progress."
    fresh_pins
    exec </dev/null  # no terminal: nothing is asked
}

fresh_db() { fresh_py database "$HOME"; }

# The apt packages that stages 2, 7 and 9 would install: downloaded here, installed by the stages.
fresh_packages() {
    local p want=(libusb-1.0-0 chrony) need=() screen=()
    ((!RTL)) || want+=(librtlsdr-dev librtlsdr0 rtl-sdr)
    case $(store_kind) in external | blocked:*) ;; *) want+=("${STORE_PACKAGES[@]}") ;; esac
    mapfile -t need < <(missing_packages
        for p in "${want[@]}"; do installed "$p" || echo "$p"; done)
    [[ $SCREEN != monitor ]] || mapfile -t screen < <(kiosk_missing)
    ((${#need[@]} + ${#screen[@]})) || return 0
    apt_update
    ((!${#need[@]})) || apt_download --no-install-recommends "${need[@]}"
    ((!${#screen[@]})) || apt_download --no-upgrade "${screen[@]}"
    # shellcheck disable=SC2034  # apt_update of install.sh reads it: the stages install from these lists and files
    APT_READY=1
    # The downloads below need git and npm.
    command -v git >/dev/null && command -v npm >/dev/null || work_2
}
fresh_mirror() {  # fresh_mirror REPO REF [download_source]: REF of REPO into the download folder
    local at=$FRESH_DL/git/$1.git net=0 get
    must git init -q --bare "$at"
    must git -C "$at" config uploadpack.allowAnySHA1InWant true
    get=(-C "$at" fetch -q --depth=1 "$GIT_BASE/$1.git" "$2")
    if [[ -z ${3-} ]]; then
        net_get "the sources of $1" git "${get[@]}"
    elif ! download_try "$3" "${get[@]}"; then  # the index's helper tries by itself
        ! network_fault "$GIT_APT_NET" "$DOWNLOAD_OUT" || net=1
        download_failed "$net" "the sources of $1"
    fi
    must git -C "$at" update-ref refs/heads/pin FETCH_HEAD
}

# A fresh run fetches every source: it removes them first. An update fetches those that will move, and the web screen's
# when its build is of another pin.
source_wanted() {  # source_wanted REPO PIN
    ((!FRESH)) || return 0
    [[ $(git -C "$SRC/$1" rev-parse HEAD 2>/dev/null) != "$2" ]] ||
        [[ $1 == mARScom-web && $(cat "$STATE/web.pin" 2>/dev/null) != "$2" ]]
}

# Everything that the stages take from the network, before anything is stopped or removed (a fresh run) or a source
# folder moves (an update). The stages then take the sources and the npm packages from the download folder. git checks
# each commit, npm each hash of the lock file.
fresh_fetch() {
    local r ref sha='' pins web=0 want=() repos=("${REPOS[@]}")
    ((!FRESH)) || say "Fresh run: download (nothing is stopped or removed before this is done)"
    must rm -rf "$FRESH_DL"  # nothing of an earlier run
    must mkdir -p "$FRESH_DL/git"
    ((!FRESH)) || fresh_packages
    # An update with no MARSCOM_INDEX_REF keeps the pins that the installation has.
    if ((FRESH)) || [[ -n ${MARSCOM_INDEX_REF-} ]]; then
        fresh_mirror mARScom "${MARSCOM_INDEX_REF:-main}"
        sha=$(git -C "$FRESH_DL/git/mARScom.git" rev-parse refs/heads/pin) || refuse "The pins cannot be read."
        pins=$(git -C "$FRESH_DL/git/mARScom.git" show "$sha:station-pins.txt")
    else
        pins=$(<"$SRC/mARScom/station-pins.txt")
    fi
    # A transmitter on a Pi: stage 8 also takes the DRAWS helpers.
    [[ -z $VALUES ]] || ! station_py "$RADIO_PY" head "$VALUES" "$STATE" "$TREE" || repos+=("$DRAWS_REPO")
    for r in "${repos[@]}"; do
        if [[ $r == "$DRAWS_REPO" ]]; then ref=$DRAWS_PIN
        else ref=$(awk -v r="$r" '$1 == r {print $2}' <<<"$pins"); fi
        ! source_wanted "$r" "$ref" || want+=("$r $ref")
    done
    if ((!FRESH && ${#want[@]})); then
        say "Update: download (no source folder is changed before this is done)"
        fresh_packages
    fi
    for r in "${want[@]}"; do
        fresh_mirror "${r% *}" "${r#* }" download_source
        [[ ${r% *} != mARScom-web ]] || web=1
    done
    if ((web)); then
        # A new npm cache, filled from the lock file of the pin. No script of a package runs here.
        export npm_config_cache=$FRESH_DL/npm-cache npm_config_prefer_offline=true
        must git init -q "$FRESH_DL/web"
        must git -C "$FRESH_DL/web" fetch -q --depth=1 "$FRESH_DL/git/mARScom-web.git" refs/heads/pin
        must git -C "$FRESH_DL/web" -c advice.detachedHead=false checkout -q --detach FETCH_HEAD
        npm_ci "$FRESH_DL/web" --ignore-scripts
        must rm -rf "$FRESH_DL/web"
    fi
    ((FRESH || ${#want[@]})) || [[ -n $sha ]] || return 0  # nothing was downloaded
    [[ -z $sha ]] || export MARSCOM_INDEX_REF=$sha
    GIT_BASE=$FRESH_DL/git
    ((!FRESH)) || fresh_busy  # the downloads take time: a test or a transmission can have started
}

# "scope unit active" and "scope unit enabled|disabled" lines; a unit that was not there has none.
fresh_note_units() {
    local u
    for u in "${FRESH_SYSTEM[@]}" "$FRESH_SCREEN" "${FRESH_KEYERS[@]}"; do
        ! systemctl is-active -q "$u" || echo "system $u active"
        if systemctl cat "$u" >/dev/null 2>&1; then
            if systemctl is-enabled -q "$u" 2>/dev/null; then echo "system $u enabled"; else echo "system $u disabled"; fi
        fi
    done
    for u in "${FRESH_USER[@]}"; do ! systemctl --user is-active -q "$u" || echo "user $u active"; done
}
fresh_was() { grep -qxF "$1 $2 $3" "$FRESH_UNITS"; }

fresh_begin() {
    local u i p saved out
    FRESH_BEGUN=1
    say "Fresh run: what must be held"
    out=$(sudo -n python3 -IB "$FRESH_PY" take "$HOME" "$FRESH_BASELINE") || die "What must be held was not noted. $out"
    say "$out"
    sudo -n chown "$(id -u):$(id -g)" "$FRESH_BASELINE" || die "What must be held was not noted."

    # A run after a killed one: the state before that one counts too.
    if [[ -f $FRESH_TX ]]; then
        TX_START+=$'\n'$(grep -E '^(active|enabled|transmitter) ' "$FRESH_TX")
    fi
    printf '%s\n' "$TX_START" >"$FRESH_TX" || die "Cannot write $FRESH_TX"
    saved=$(cat "$FRESH_UNITS" 2>/dev/null)
    if [[ -n $saved ]]; then
        # Its unit lines win for "enabled": the killed run can have changed it.
        { echo "$saved"; fresh_note_units | grep ' active$'; } | sort -u >"$FRESH_UNITS.new"
    else
        fresh_note_units >"$FRESH_UNITS.new"
    fi
    mv "$FRESH_UNITS.new" "$FRESH_UNITS" || die "Cannot write $FRESH_UNITS"

    say "Fresh run: stop the services"
    for u in "${FRESH_SYSTEM[@]}"; do ! systemctl is-active -q "$u" || must sudo systemctl stop "$u"; done
    ! systemctl --user is-active -q gale-rx-decode || must systemctl --user stop gale-rx-decode
    for ((i = 0; i < 600; i++)); do  # the controller's mover moves recordings: it ends by itself
        systemctl --user is-active -q gale-rx-mover 2>/dev/null || break
        sleep 1
    done
    ((i < 600)) || die "The controller's mover of recordings still runs."
    for u in "${FRESH_USER[@]}"; do ! systemctl --user is-active -q "$u" || must systemctl --user stop "$u"; done
    ! systemctl --user is-active -q marscom-health.service || must systemctl --user stop marscom-health.service
    # A oneshot that runs is "activating", which is-active does not count.
    ! systemctl --user cat ale-catchup.service >/dev/null 2>&1 || must systemctl --user stop ale-catchup.service
    ! systemctl is-active -q "$FRESH_SCREEN" || must sudo systemctl stop "$FRESH_SCREEN"

    say "Fresh run: the core's database"
    out=$(fresh_py aside "$(fresh_db)" "$(date -u +%Y%m%dT%H%M%SZ)" "$CONF") ||
        die "The core's database was not set aside. $out"
    say "$out"

    say "Fresh run: remove what the installation built"
    while read -r p; do
        [[ -e $p || -L $p ]] || continue
        must rm -rf "$p"
    done < <(fresh_removals)
    FRESH_START=$(date +%s)
    # A test's stop or change in the middle of a run.
    [[ ${MARSCOM_DISPOSABLE-} != 1 || -z ${MARSCOM_TEST_AFTER_REMOVE-} ]] || bash -c "$MARSCOM_TEST_AFTER_REMOVE"
}

# Stage 8, before the station values: an earlier controller with a radio keeps stage 8 from building its tree.
fresh_tree() {
    [[ -f $TREE/tools/gale_rx.py ]] || build_tree
}

# Start again what ran before. Keying units are not started here.
fresh_resume() {  # fresh_resume scope unit...
    local scope=$1 u ctl
    shift
    for u in "$@"; do
        fresh_was "$scope" "$u" active || continue
        if [[ $scope == system ]]; then ctl=(sudo systemctl); else ctl=(systemctl --user); fi
        ! "${ctl[@]}" is-active -q "$u" || continue
        "${ctl[@]}" cat "$u" >/dev/null 2>&1 || continue  # a screen that --screen none removed
        run "${ctl[@]}" reset-failed "$u" || true
        run "${ctl[@]}" start "$u" || say "  $u did not start."
    done
}
# What was disabled stays disabled.
fresh_disabled() {
    local u
    for u in "${FRESH_SYSTEM[@]}" "${FRESH_KEYERS[@]}"; do
        fresh_was system "$u" disabled && systemctl is-enabled -q "$u" 2>/dev/null || continue
        if fresh_was system "$u" active; then run sudo systemctl disable "$u"
        else run sudo systemctl disable --now "$u"; fi || say "  $u could not be disabled again."
    done
}

# After the stages: services, gale-key, the record, --verify and the proof of the programs.
fresh_end() {
    local u tuner=0 out rc
    fresh_resume user "${FRESH_USER[@]}"
    fresh_resume system "${FRESH_SYSTEM[@]}" "$FRESH_SCREEN"
    for u in "${FRESH_KEYERS[@]}"; do
        fresh_was system "$u" active || continue
        say "  Restarts $u, which ran before this run, for its new code."
        run sudo systemctl reset-failed "$u" || true
        must sudo systemctl try-restart "$u"
    done
    fresh_disabled
    for u in "${FRESH_USER[@]}"; do
        ! fresh_was user "$u" active || systemctl --user is-active -q "$u" || die "$u ran before this run and does not now."
    done
    for u in "${FRESH_SYSTEM[@]}" "${FRESH_KEYERS[@]}"; do
        ! fresh_was system "$u" active || systemctl is-active -q "$u" || die "$u ran before this run and does not now."
    done
    save_record
    say "Fresh run: verify"
    out=$(verify) || die "$out"
    say "$out"
    say "Fresh run: proof of the programs"
    [[ ! -f $TUNER_UNIT ]] || tuner=1
    out=$(fresh_py programs "$FRESH_DOC" "$FRESH_START" "$HOME" "$SRC" "$STATION_SRC" "$FRESH_PROGRAMS" "$tuner" \
        "${MELPE_SRC:+1}")
    rc=$?
    say "$out"
    ((rc == 0)) || die "A program of the list was not built in this run."
}

# Every exit of a fresh run that began: the records are compared, and after a failure the services come back.
fresh_finish() {  # fresh_finish RC; returns the exit code
    local rc=$1 out
    ((FRESH_BEGUN)) || return "$rc"
    FRESH_BEGUN=0
    if ((rc)) && [[ -e $FRESH_UNITS ]]; then  # with no note of the units, nothing was stopped
        fresh_resume user "${FRESH_USER[@]}"
        fresh_resume system "${FRESH_SYSTEM[@]}" "$FRESH_SCREEN"
        fresh_disabled
    fi
    if [[ -z ${STOPPED-} || -f $FRESH_BASELINE ]]; then  # a stop before the note: there is nothing to compare
        say "Fresh run: the records"
        out=$(sudo -n python3 -IB "$FRESH_PY" compare "$HOME" "$FRESH_BASELINE" "$VALUES") || rc=1
        say "$out"
        sudo -n chown "$(id -u):$(id -g)" "$FRESH_BASELINE.breach" 2>/dev/null
        rm -f "$FRESH_BASELINE"
    fi
    # After a failure the next run takes the state before this one with it.
    ((rc)) || rm -f "$FRESH_UNITS" "$FRESH_TX"
    ((rc)) || rm -rf "$FRESH_DL"
    return "$rc"
}
