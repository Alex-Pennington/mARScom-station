#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
#
# Install the mARScom message core, web screen and station controller on this computer. No radio
# hardware is needed: without station values the controller runs with no radio (radio = none). Run it on the station computer as the station user (not as root). sudo can ask for a password.
#
#   scripts/install.sh --guided     check this computer, install, then open the operator editor
#   scripts/install.sh              all stages
#   scripts/install.sh --dry-run    change nothing; print each command and file
#   scripts/install.sh --stage N    run stage N only
#   scripts/install.sh --to N       run the stages up to N
#   scripts/install.sh --verify     compare the installed files and units with the record; change nothing
#   scripts/install.sh --keep-desktop  stage 1 masks ModemManager only; the desktop and services stay
#   scripts/install.sh --quiet      turn the desktop and services off again after one of these two
#   scripts/install.sh --undo-quiet    put back what stage 1 turned off, then stop
#   scripts/install.sh --fresh --station-files DIR [--screen monitor|none]
#                                   remove what the installation built and build every program again from
#                                   source; records, tables and the old database are held. Everything from
#                                   the network is downloaded before the first stop or removal. No terminal, no
#                                   questions. Exit 0 passed, 1 a step failed or RECORDS BREACH, 2 refused
#                                   before any change. With --dry-run: print the plan
#   scripts/install.sh --station-files DIR
#                                   also set the operator's own values (stage 8): call, address
#                                   book, channel plan, tables, identity and 5066 files. The channel plan
#                                   also gets the calling, data and voice rows of each worked service
#   --review-values                interactive review for guided setup with --station-files
#   --peer-station-files DIR        the station files of another station: the 5066 peer map is built
#                                   from its identity files. Give it once for each station
#
# Stage 9, the SDRplay receiver (receive only). The vendor's driver is installed only with both:
#   --sdrplay-run FILE              the SDRplay API 3.15.2 installer for Linux, from the vendor
#   --accept-sdrplay-licence        you have read the vendor's licence and you accept it
#
# Stage 9, MELPe voice. The source is private and is not in this repository:
#   --melpe-source DIR              the operator's own copy of it (its CMakeLists.txt); built and installed
#                                   for the voice profiles. Without it those profiles are absent.
#
# Stage 7, the station screen on a monitor. With no option the script asks, or keeps what is there
# when there is no terminal.
#   --screen monitor   the monitor shows the station screen from the start of the computer
#   --screen none      remove what this stage made and give tty1 its login again
#
# Stage 1 turns off the desktop at start and the services that a station does not use. After
# --keep-desktop or --undo-quiet, later runs keep the desktop until a run with --quiet.
# Stage 0 (preflight) and stage 10 (lock check) always run. This script unlocks nothing: a station
# that was set up to transmit passes stage 10 only while nothing is new or looser than at the start. It
# writes no step marker, grants no ALE answer and enables no keying service. With no radio the
# controller refuses every request that would key, tune or order a transmission. Stage 8 does not
# change a radio that someone else configured. With --station-files it installs the radio side of a
# transmitter on this computer by USB (gale-key installed, not enabled) and the LDG tuner daemon. For a
# transmitter on a Raspberry Pi it installs this computer's side only and never changes the Pi.
# MARSCOM_INDEX_REF=REF takes the pins of that index commit or branch (first run: main).
# The version of this folder must be that of the version list (docs/operator-setup.md, "Update a station"). If the
# files that the installer uses differ, the run stops with exit 2 before any change.
# MARSCOM_GIT_BASE=URL takes the sources from URL/REPO.git instead of GitHub.
# A run that Ctrl-C, TERM or HUP stops ends with 130, 143 or 129, after the lock check.
# --fresh is in scripts/install_fresh.sh. Design: docs/install-from-scratch.md.
set -uo pipefail

PATH=/usr/sbin:/usr/bin:/sbin:/bin  # the system's tools only, never a private toolchain
export PATH LC_ALL=C.UTF-8
# A download that sends nothing ends: git gives up after 60 s below 1000 bytes/s. apt and npm have their own limits.
export GIT_HTTP_LOW_SPEED_LIMIT=1000 GIT_HTTP_LOW_SPEED_TIME=60
export XDG_RUNTIME_DIR=${XDG_RUNTIME_DIR:-/run/user/$(id -u)}
umask 022

BASE=$HOME/.local/share/marscom-install
STATE=$HOME/.local/state/marscom-install
SRC=$BASE/src CORE=$BASE/core WEB=$BASE/web CAPTURES=$BASE/captures
CORE_APP=phoenix-nest-mars  # the core's folders on the station
DATA=$HOME/.local/share/$CORE_APP
CONF=$HOME/.config/$CORE_APP/appliance.conf
UNIT=$HOME/.config/systemd/user/appliance-core.service
BIN=$HOME/.local/bin
EXAMPLE=$HOME/.local/share/appliance-core/appliance.conf.example
# MARSCOM_GIT_BASE: another place that holds REPO.git for each repository (a fresh setup from saga gives the station's
# own copies, ~/.local/share/marscom-git).
GIT_BASE=${MARSCOM_GIT_BASE:-https://github.com/Alex-Pennington}
REPOS=(mARScom-apps mARScom-network mARScom-contracts mARScom-web mARScom-modem mARScom-link mARScom-harness)
# The controller's station files are those of the checkout that holds this script. A script copied
# alone takes the station repository at the index's pin.
OWN=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
if [[ -f $OWN/tools/gale_rx.py ]]; then STATION_SRC=$OWN; else STATION_SRC=$SRC/mARScom-station; REPOS+=(mARScom-station); fi
TREE=$BASE/station                  # the controller's files: station, modem, link, web and harness, as one tree
TABLES=/etc/greybeard-ale
GALE_DATA=$HOME/.local/share/greybeard-ale/private/rx-sched
RX_CONF=$GALE_DATA/gale-rx.conf
RX_UNIT=/etc/systemd/system/gale-rx.service
CTL=/run/gale-rx/control.sock
PACKAGES=(ca-certificates git build-essential cmake pkg-config python3 libsqlite3-dev libssl-dev
          zlib1g-dev libexpat1-dev python3-numpy python3-scipy python3-serial alsa-utils acl codec2 libsndfile1
          openssh-client nodejs npm)
# The DRAWS helpers (the core repository's stations/draws-pi) for a transmitter on a Pi, at the index's pin of that
# repository (I:station-tree.py).
DRAWS_PIN=f1e2d4024907cf46389875acc77d6846b5e70cc2
DRAWS_REPO=phoenix_nest_mars  # install_fresh.sh reads it
KEYING_UNITS=('gale-key*' 'gale-rx*' 'gale-live*' 'gale-appa*' 'gale-rtp*')
MARKERS=(DUMMY_LOAD_CONFIRMED PTT_CONFIRMED ON_AIR_ENABLED)
QUIET_UNITS=(cups.service cups.socket cups.path cups-browsed.service bluetooth.service kerneloops.service
             switcheroo-control.service accounts-daemon.service networkd-dispatcher.service anacron.timer
             fwupd-refresh.timer man-db.timer motd-news.timer plocate-updatedb.timer)
QUIET_RECORD=$STATE/quiet.record    # what stage 1 turned off, for --undo-quiet
NO_MONITOR=$STATE/no-monitor       # the answer "no monitor", for later runs
KEEP_MARK=$STATE/keep-desktop      # the choice to keep the desktop, for later runs
KEY_STATE=/var/lib/gale-key
URL=http://127.0.0.1:4101/
KIOSK_DIR=/opt/gale/kiosk
KIOSK_UNIT=/etc/systemd/system/gale-kiosk.service
KIOSK_FALLBACK=/etc/systemd/system/gale-kiosk-fallback.service
KIOSK_DESCRIPTION="Station screen on the monitor (tty1)"
# Files of mARScom-web kiosk/ at the pin: name, place, mode.
KIOSK_FILES=("gale-kiosk-launch $KIOSK_DIR/gale-kiosk-launch 755" "wait.html $KIOSK_DIR/wait.html 644"
             "wait.js $KIOSK_DIR/wait.js 644" "wait.css $KIOSK_DIR/wait.css 644"
             "gale-kiosk.pam /etc/pam.d/gale-kiosk 644"
             "gale-kiosk-policy.json /etc/chromium/policies/managed/gale-kiosk.json 644")
SCREEN=''
SDR_RUN='' SDR_ACCEPT=0 MELPE_SRC=''
# SDRplay_RSP_API-Linux-3.15.2.run. The MARSCOM_ name is for tests with a stand-in.
SDR_SHA=${MARSCOM_SDRPLAY_SHA:-3a97ca764263bbe76fb0f2220e6408942357e8864c19e1408a6d6987af382fe3}

NAMES=([0]="Preflight" [1]="Quiet the computer" [2]="Packages" [3]="Sources" [4]="Message core"
       [5]="Web screen" [6]="Settings and service" [7]="Station screen" [8]="Radio" [9]="Receiver" [10]="Lock check")
RESULT=()
FRESH=0 REVIEW=0
APT_READY=0  # --fresh read the package lists and downloaded the packages before its removal
DRY=0 VERIFY=0 CHANGED=0 KEEP=0 AGAIN=0 UNDO=0 ONLY='' TO=10 LOG='' CURRENT='' FETCHED='' VALUES='' APPLIED=0
PEERS=()
ARGS=("$@")  # as given, for a message that shows the command
INDEX_GIVEN=${MARSCOM_INDEX_REF-}  # as given: the run changes the variable
STOPPED='' RUNNING=0 LAST=''  # the signal that stopped the run; the stages run; the last stage that ended
FETCHING=0  # the download of an update, before a source folder moves
VERSION_LATE=0  # git was not there: the version of this folder is compared after stage 3
VERSION_REFUSED=0
VALUES_PY=$STATION_SRC/scripts/station_values.py
IDLE_SRC=$STATION_SRC/integration/tools/health_sample.py  # the idle CPU sampler
RADIO_PY=$STATION_SRC/scripts/station_radio.py
TUNER_UNIT=$HOME/.config/systemd/user/ldg-tuner.service

usage() { sed -n '3,/^set -uo/p' "$0" | sed '$d;s/^# \{0,1\}//'; }
if [[ ${1-} == --guided ]]; then
    shift
    [[ -f $OWN/scripts/station_setup.py ]] || { echo "Use --guided in the full Station checkout." >&2; exit 2; }
    MARSCOM_GUIDED_RUN=$(printf '%q ' "$0" --guided "$@")  # for the report of a stopped run
    export MARSCOM_GUIDED_RUN
    exec python3 -IB "$OWN/scripts/station_setup.py" "$@"
fi
while (($#)); do
    case $1 in
        --review-values) REVIEW=1 ;;
        --dry-run) DRY=1 ;;
        --verify) VERIFY=1 ;;
        --fresh) FRESH=1 ;;
        --keep-desktop) KEEP=1 AGAIN=0 ;;
        --quiet) AGAIN=1 KEEP=0 ;;
        --undo-quiet) UNDO=1 ;;
        --stage) ONLY=${2-}; shift ;;
        --to) TO=${2-}; shift ;;
        --station-files) VALUES=${2-}; [[ -n $VALUES ]] || { echo "A directory is missing after --station-files." >&2; exit 2; }; shift ;;
        --peer-station-files) [[ -n ${2-} ]] || { echo "A directory is missing after --peer-station-files." >&2; exit 2; }; PEERS+=("$2"); shift ;;
        --sdrplay-run) SDR_RUN=${2-}; [[ -n $SDR_RUN ]] || { echo "A file is missing after --sdrplay-run." >&2; exit 2; }; shift ;;
        --accept-sdrplay-licence) SDR_ACCEPT=1 ;;
        --melpe-source) MELPE_SRC=${2-}; [[ -n $MELPE_SRC ]] || { echo "A directory is missing after --melpe-source." >&2; exit 2; }; shift ;;
        --screen) SCREEN=${2:-?}; shift ;;
        -h|--help) usage; exit 0 ;;
        *) echo "Unknown option: $1. Use --help." >&2; exit 2 ;;
    esac
    shift || { echo "A value is missing after the last option." >&2; exit 2; }
done
((!${#PEERS[@]})) || [[ -n $VALUES ]] || { echo "--peer-station-files goes with --station-files." >&2; exit 2; }
if ((REVIEW)) && { [[ -z $VALUES ]] || ((FRESH || ${#PEERS[@]})); }; then
    echo "Use --review-values with one local --station-files folder only." >&2
    exit 2
fi
[[ $SCREEN =~ ^(monitor|none)?$ ]] || { echo "--screen is monitor or none." >&2; exit 2; }
for n in "$TO" "${ONLY:-0}"; do
    [[ $n =~ ^([0-9]|10)$ ]] || { echo "A stage is a number from 0 to 10." >&2; exit 2; }
done

# Stage 8 removes TREE and copies it again from STATION_SRC. Started from the installed copy, the two are one folder,
# and the run would delete its own source. --verify, --dry-run and --undo-quiet do not touch TREE.
if ((!VERIFY && !DRY && !UNDO)) && [[ $(realpath -m -- "$STATION_SRC")/ == "$(realpath -m -- "$TREE")"/* ]]; then
    again="the mARScom-station folder that you installed from"
    [[ ! -f $SRC/mARScom-station/scripts/install.sh ]] || again=$SRC/mARScom-station
    echo "REFUSED: This is the installed copy of the program." >&2
    echo "An installation from it deletes its own files." >&2
    echo "Nothing was changed. Start scripts/install.sh in" >&2
    echo "$again." >&2
    echo "If you do not have that folder, get it with this command:" >&2
    echo "  git clone $GIT_BASE/mARScom-station.git" >&2
    exit 2
fi

# ---- Output and log ----

# The log holds no address and no home path (the user name can be a call).
mask() {
    sed -u -E -e "s|${HOME}|~|g" -e 's/127\.0\.0\.1/LOOPBACK/g' \
        -e 's/\b([0-9]{1,3}\.){3}[0-9]{1,3}\b/x.x.x.x/g' -e 's/LOOPBACK/127.0.0.1/g'
}
log() { [[ -z $LOG ]] || printf '%s %s\n' "$(date -u +%H:%M:%S)" "$*" | mask >>"$LOG"; }
# A line on the screen is at most 80 columns; the log keeps it whole. A command that the person copies stays whole:
# a line that starts as one, and each line of say_command. A word longer than a line (a path) is not cut.
wrap() {
    local line lead rest part
    while IFS= read -r line; do
        if ((${#line} <= 80)) ||
            [[ $line =~ ^\ *((cd|export|git|python3|sudo|bash)\ |([^\ ]*/)?install\.sh(\ |$)|[A-Z_][A-Z0-9_]*=) ]]; then
            printf '%s\n' "$line"
            continue
        fi
        lead=${line%%[! ]*} rest=${line#"${line%%[! ]*}"}
        while ((${#lead} + ${#rest} > 80)); do
            part=${rest:0:81-${#lead}}
            if [[ $part == *' '* ]]; then part=${part% *}; else part=${rest%% *}; fi
            printf '%s%s\n' "$lead" "$part"
            rest=${rest:${#part}}
            rest=${rest#"${rest%%[! ]*}"}
        done
        [[ -z $rest ]] || printf '%s%s\n' "$lead" "$rest"
    done <<<"$1"
}
say() { wrap "$*"; log "$*"; }
say_command() { printf '%s\n' "$*"; log "$*"; }
die() {  # die WHY [LINES]; LINES are a command or settings to copy, and each stays whole
    say "STOP: $1" >&2
    [[ -z ${2-} ]] || say_command "$2" >&2
    [[ -z $LOG ]] || say "The log is $LOG" >&2
    exit 1
}
would() { printf '  would %s\n' "$*"; }

# Another program can hold the package system, and an update window takes the keyboard while a password is typed.
# Both are looked for, read only. Nothing here stops or changes a program.
LOCKS=(/var/lib/dpkg/lock-frontend /var/lib/dpkg/lock /var/lib/apt/lists/lock /var/cache/apt/archives/lock)
LOCK_LOOK=2  # seconds between two looks while a package command runs
program_name() {  # program_name PID: what the person knows the program as
    local a argv=()
    { mapfile -d '' -t argv <"/proc/$1/cmdline"; } 2>/dev/null
    for a in "${argv[@]:0:4}"; do
        case ${a##*/} in
            mintUpdate | mintUpdate.py | mintupdate) echo "the Update Manager"; return ;;
            update-manager) echo "the Software Updater"; return ;;
            unattended-upgrade | unattended-upgrades) echo "the work of the automatic updates"; return ;;
            synaptic) echo "the Synaptic Package Manager"; return ;;
            apt | apt-get | aptitude | dpkg) echo "another installation program"; return ;;
        esac
    done
    echo "another program"
}
ours() {  # ours PID: this run started it
    local p=$1 key value
    while ((p > 1)); do
        ((p != $$)) || return 0
        value=0
        while read -r key value _; do [[ $key != PPid: ]] || break; done 2>/dev/null <"/proc/$p/status"
        [[ $key == PPid: ]] || return 1
        p=$value
    done
    return 1
}
lock_holder() {  # the name of a program, not of this run, that holds a package lock; empty when none does
    local f maj min ino pid at table _n _kind _how _mode
    # In one piece: bash goes back in the file after each line, and the list can change between two lines.
    table=$(</proc/locks)
    for f in "${LOCKS[@]}"; do
        read -r maj min ino < <(stat -c '%Hd %Ld %i' "$f" 2>/dev/null) || continue
        # A line "-> ..." is a program that waits. Its fields are shifted and never match.
        while read -r _n _kind _how _mode pid at _; do
            # A btrfs folder shows a device of its own (major 0) that the list of locks does not have.
            [[ $at == "$(printf '%02x:%02x:%d' "$maj" "$min" "$ino")" || ($maj == 0 && $at == *:"$ino") ]] || continue
            ((pid > 0)) && ! ours "$pid" || continue
            program_name "$pid"
            return
        done <<<"$table"
    done
}
update_window() {  # the name of an update program that runs, with or without a window; empty when none does
    local d name
    for d in /proc/[0-9]*; do
        name=$(program_name "${d#/proc/}")
        case $name in "the Update Manager" | "the Software Updater") echo "$name"; return ;; esac
    done
}

# While a command runs for a long time, the screen says so: after PROGRESS_FIRST seconds, then each GAP seconds. Only a
# run on a terminal does this, and only on the screen: the log and the output that a program reads do not change.
PROGRESS=0 PROGRESS_FIRST=30 TICKER='' GAP=0
progress_gap() {  # progress_gap SECONDS_SO_FAR; sets GAP. Lines get rarer, so hours do not fill the screen.
    GAP=$(($1 < 300 ? 60 : $1 < 1800 ? 300 : 600))
}
progress_what() {  # progress_what COMMAND...: what it does, in plain words
    case " $* " in
        *" apt-get "*) echo "packages" ;;
        *"/packaging/install.sh "*) echo "message core, build and tests" ;;
        *" npm "*" ci "*) echo "npm packages" ;;
        *" cmake --build "*) echo "build of programs" ;;
        *" fetch "*) echo "download of the sources" ;;
        *) if [[ -n $CURRENT ]]; then echo "${NAMES[CURRENT],,}"; else echo "preparation"; fi ;;
    esac
}
# The lines of one command, until its input ends. No process of its own waits: read does, so nothing can stay behind,
# also when the installer is killed. A sudo command can wait for a password, and then it does not work yet.
progress_lines() {  # progress_lines WHAT FIRST_WORD
    local start=$SECONDS s t ask=0 next wait held seen=''
    [[ $2 != sudo ]] || ask=1
    GAP=$PROGRESS_FIRST
    next=$((start + GAP))
    while true; do
        wait=$GAP
        [[ $1 != packages ]] || wait=$LOCK_LOOK
        read -r -t "$wait"
        (($? > 128)) || return 0
        if [[ $1 == packages ]]; then
            held=$(lock_holder)
            if [[ -n $held && $held != "$seen" ]]; then
                printf '  The installer waits: %s holds the package system.\n' "$held"
                printf '  Close it, or wait until it has ended. The installer then goes on by itself.\n'
                printf '  It waits at most 10 minutes.\n'
            fi
            seen=$held
            ((SECONDS >= next)) || continue
        fi
        s=$((SECONDS - start))
        if ((s < 60)); then t="$s seconds"
        elif ((s < 3600)); then t="$((s / 60)) min"
        else t="$((s / 3600)) h $((s % 3600 / 60)) min"; fi
        # -N: this question must not make the password of sudo count longer.
        if ((ask)) && sudo -n -N true 2>/dev/null; then ask=0; fi
        if ((ask)); then
            printf '\n  This command has not ended: %s. Time: %s. If the screen asks for your password, type it.\n' "$1" "$t"
        else
            printf '  The installer still works: %s. Time: %s.\n' "$1" "$t"
        fi
        progress_gap "$s"
        next=$((SECONDS + GAP))
    done
}
# The command gets 7>&-: the lines end when the installer closes 7. Its standard input does not change.
progress_start() {  # progress_start COMMAND...
    ((PROGRESS)) || return 0
    exec 7> >(progress_lines "$(progress_what "$@")" "$1" >&3 2>/dev/null)
    TICKER=$!
}
progress_stop() {  # no line comes after this
    [[ -n $TICKER ]] || return 0
    exec 7>&-
    kill -KILL "$TICKER" 2>/dev/null  # not only the closed 7: a function that was cut by a signal can still hold it
    wait "$TICKER" 2>/dev/null
    TICKER=''
}
# Run a command. Its output goes to the log. A dry run only prints it.
run() {
    if ((DRY)); then would "run: $*"; return 0; fi
    log "+ $*"
    progress_start "$@"
    "$@" 2>&1 7>&- | mask >>"$LOG" 7>&-
    local rc=${PIPESTATUS[0]}
    progress_stop
    log "= exit $rc"
    return "$rc"
}
must() {
    run "$@" && return 0
    tail -n 30 "$LOG" >&2
    die "This command failed:" "  $*"
}
# As must, for a command whose output can hold the station call: log the result only.
quiet() {
    if ((DRY)); then would "run: $*"; return 0; fi
    log "+ $*"
    progress_start "$@"
    "$@" >/dev/null 2>&1 7>&-
    local rc=$?
    progress_stop
    log "= exit $rc"
    ((rc == 0)) || die "This command failed:" "  $*"
}
record() {  # record FILE TEXT
    if ((DRY)); then would "write $1"; return 0; fi
    log "write $1"
    printf '%s\n' "$2" >"$1" || die "Cannot write $1"
}

# ---- Downloads ----

# The lines that mean a network failure. A hash that does not agree is never one.
NPM_NET='^npm (ERR!|error) code (ECONNRESET|ECONNREFUSED|ECONNABORTED|ETIMEDOUT|ESOCKETTIMEDOUT|ENOTFOUND|EAI_AGAIN|ENETUNREACH|EHOSTUNREACH|ENETDOWN|EPIPE|ERR_SOCKET_TIMEOUT|EIDLETIMEOUT|E408|E429|E5[0-9][0-9])$'
GIT_APT_NET='Could not resolve|Temporary failure resolving|Failed to connect|Could not connect|Unable to connect|Connection (reset|refused|timed out|failed)|Operation timed out|Operation too slow|Network is unreachable|Cannot initiate the connection|Error reading from server|Something wicked happened|early EOF|RPC failed|hung up unexpectedly|GnuTLS recv error|returned error: 5[0-9][0-9]'
network_fault() {  # network_fault PATTERN OUTPUT
    ! grep -qE 'Hash Sum mismatch|EINTEGRITY' <<<"$2" && grep -qE "$1" <<<"$2"
}
# One try of a download. Its output goes to the log and stays in DOWNLOAD_OUT.
download_try() {  # download_try COMMAND...
    local rc
    log "+ $*"
    progress_start "$@"
    DOWNLOAD_OUT=$("$@" 2>&1 7>&-)
    rc=$?
    progress_stop
    [[ -z $DOWNLOAD_OUT ]] || printf '%s\n' "$DOWNLOAD_OUT" | mask >>"${LOG:-/dev/null}"
    log "= exit $rc"
    return "$rc"
}
# The end of a run whose download failed. Before the removal of a fresh run it is a refusal (exit 2). The old
# installation is named only when this run and no earlier one that did not end well changed it.
download_failed() {  # download_failed 1|0 (the network or not) WHAT
    local text="The command for $2 failed. This is not a network failure. The log gives the cause."
    (($1 == 0)) || text="The internet connection broke. The download of $2 did not finish. You can start the setup again."
    [[ -z $LOG ]] || tail -n 30 "$LOG" >&2
    ((FRESH && !FRESH_BEGUN)) || die "$text"
    [[ -e $FRESH_UNITS ]] || text+=" The old installation was not changed."
    say "REFUSED: $text" >&2
    [[ -z $LOG ]] || say "The log is $LOG" >&2
    exit 2
}
# The one rule for the tries of a download: six when a try fails soon, and three that lasted 45 s or more are the
# last (a line that sends nothing). TRY returns 0 when done and 1 for a network failure; else it ends the run.
retry() {  # retry WHAT TRY...
    local what=$1 wait start long=0
    shift
    for wait in 10 20 30 30 30 ''; do
        start=$SECONDS
        "$@" && return 0
        ((SECONDS - start < 45 || ++long < 3)) && [[ -n $wait ]] || return 1
        say "  The download of $what failed. The next try starts in $wait seconds."
        sleep "$wait"
    done
}
# npm ci with the versions and hashes of the lock file.
npm_try() {  # npm_try DIR [OPTION...]
    local dir=$1
    shift
    log "npm packages: try $((++tried))"
    # Three connections: with npm's 15, a socket waits longer than npm allows on a 100 kB/s line, and the
    # download fails. No retries of npm itself: on a stalled line each takes minutes, and the tries are here.
    download_try npm --prefix "$dir" ci --no-audit --no-fund --maxsockets=3 --fetch-retries=0 "$@" && return 0
    network_fault "$NPM_NET" "$DOWNLOAD_OUT" || download_failed 0 "the npm packages"
    return 1
}
npm_ci() {  # npm_ci DIR [OPTION...]
    if ((DRY)); then would "run: npm --prefix $1 ci --no-audit --no-fund"; return 0; fi
    local tried=0
    retry "the npm packages" npm_try "$@" || download_failed 1 "the npm packages"
}
net_try() {  # net_try WHAT COMMAND...
    local what=$1
    shift
    download_try "$@" && return 0
    network_fault "$GIT_APT_NET" "$DOWNLOAD_OUT" || download_failed 0 "$what"
    return 1
}
# A download with the tries of the rule. Any failure that is not the network ends the run at once.
net_get() {  # net_get WHAT COMMAND...
    local what=$1
    shift
    if ((DRY)); then would "run: $*"; return 0; fi
    retry "$what" net_try "$what" "$@" || download_failed 1 "$what"
}

# The sources of stage 3: the tries and waits of the index's download-source.sh, but a try that lasted 45 s or more
# waited for a line that sends nothing (git waits about 134 s for a connection), and three of those are the last.
download_source() {
    local wait start stalled=0
    for wait in 2 5 10 20 30; do
        start=$SECONDS
        git "$@" && return 0
        ((SECONDS - start < 45)) || ((++stalled < 3)) || return 1
        printf 'Git download failed. Retrying in %s seconds.\n' "$wait" >&2
        sleep "$wait"
    done
    git "$@"
}
# No retries of apt itself: with them, a download on a lost line did not end in 20 minutes. The tries are here.
# The time limit is for a connection that sends nothing, so a slow line that still receives data goes on.
APT=(sudo env DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=600
    -o Acquire::Retries=0 -o Acquire::http::Timeout=30 -o Acquire::https::Timeout=30)
APT_OUT=''  # the lines of the last "apt-get update"
apt_lists() {
    local rc
    download_try "${APT[@]}" update
    rc=$?
    APT_OUT=$DOWNLOAD_OUT
    return "$rc"
}
# "apt-get update" exits 0 with no network, so its lines count too. It has three tries and never ends a run for the
# network: the download of the packages reads the lists again at each try and decides. So one dead package source
# does not stop a run, and a stalled line does not get the tries twice.
lists_try() {
    local rc
    apt_lists
    rc=$?
    ! network_fault "$GIT_APT_NET" "$APT_OUT" || return 1
    ((rc == 0)) || download_failed 0 "the package lists"
}
apt_update() {
    ((!APT_READY)) || return 0
    if ((DRY)); then would "run: sudo apt-get -o DPkg::Lock::Timeout=600 update"; return 0; fi
    local wait
    for wait in 10 20 ''; do
        ! lists_try || return 0
        [[ -n $wait ]] || return 0
        say "  The download of the package lists failed. The next try starts in $wait seconds."
        sleep "$wait"
    done
}
# The packages are downloaded before apt installs one, so a broken download installs nothing.
packages_try() {  # packages_try OPTION... PACKAGE...; again is that of apt_download
    ((!again++)) || apt_lists
    download_try "${APT[@]}" install --download-only -y "$@" && return 0
    network_fault "$GIT_APT_NET" "$APT_OUT"$'\n'"$DOWNLOAD_OUT" || download_failed 0 "the packages"
    return 1
}
apt_download() {  # apt_download OPTION... PACKAGE...
    ((!APT_READY && !DRY)) || return 0
    local again=0
    retry "the packages" packages_try "$@" || download_failed 1 "the packages"
}

# ---- The version of this folder ----
# The files of this folder go with the programs of one version list: the folder and the list must be of one version.
# A merge commit, documents and tests can differ, so the files that the installer uses are compared, not the commit.
# A file that the version list takes from another repository (station-files.txt: the test tools) is not compared: an
# assembled tree holds that repository's file at the path.
VERSION_SKIP=''  # those paths, one on each line
other_files() { awk '$1 != "station" && NF == 3 {print $3}' "$@" 2>/dev/null; }
listed_station() { awk '$1 == "mARScom-station" && $2 ~ /^[0-9a-f]+$/ && length($2) == 40 {print $2}' "$@" 2>/dev/null; }
own_head() { [[ -e $OWN/.git ]] && git -C "$OWN" rev-parse --verify -q HEAD 2>/dev/null; }
own_has() { [[ -e $OWN/.git ]] && git -C "$OWN" cat-file -e "$1^{commit}" 2>/dev/null; }
own_name() {  # "version X", or that it has none
    local head
    head=$(own_head) && echo "version ${head:0:12}" || echo "a folder with no version (it is not a git folder)"
}
# True when each file that the installer uses of version PIN, as repository REPO holds it, is the same in this folder.
same_files() {  # same_files REPO PIN
    local meta path list got want=() paths=()
    list=$(git -C "$1" ls-tree -r "$2" -- scripts tools plans integration/tools/health_sample.py 2>/dev/null) || return 1
    while IFS=$'\t' read -r meta path; do
        [[ $'\n'$VERSION_SKIP$'\n' != *$'\n'"$path"$'\n'* ]] || continue
        [[ -f $OWN/$path ]] || return 1
        want+=("${meta##* }") paths+=("$path")
    done <<<"$list"
    ((${#paths[@]})) || return 1
    got=$(cd "$OWN" && git hash-object --no-filters -- "${paths[@]}" 2>/dev/null) || return 1
    [[ $got == "$(printf '%s\n' "${want[@]}")" ]]
}
version_repo() {  # version_repo: an empty repository for what the comparison reads; sets VERSION_REPO
    VERSION_REPO=$STATE/version-check
    rm -rf "$VERSION_REPO"
    ((RUNNING)) || trap 'rm -rf "$STATE/version-check"' EXIT  # also when the download fails
    git init -q --bare "$VERSION_REPO" || die "Cannot make $VERSION_REPO"
}
# The index version on main whose list names station version $1; nothing when there is none or it cannot be read.
index_of() {
    local c
    version_repo
    git -C "$VERSION_REPO" fetch -q --depth=200 "$GIT_BASE/mARScom.git" main >/dev/null 2>&1 || return 0
    for c in $(git -C "$VERSION_REPO" log --format=%H FETCH_HEAD -- station-pins.txt 2>/dev/null); do
        [[ $(git -C "$VERSION_REPO" show "$c:station-pins.txt" 2>/dev/null | listed_station) != "$1" ]] ||
            { echo "$c"; return 0; }
    done
}
version_lines() {  # version_lines COMMAND...: the lines to type in this folder, then the start of the installer
    local start
    if [[ -n ${MARSCOM_GUIDED_RUN-} ]]; then start=${MARSCOM_GUIDED_RUN% }
    else start=$(printf '%q ' scripts/install.sh "${ARGS[@]}"); start=${start% }; fi
    printf '  cd %q\n' "$OWN"
    printf '  %s\n' "$@" "$start"
}
# The lines that get the version that the list names.
version_of_list() {  # version_of_list PIN
    local lines=()
    [[ -z $INDEX_GIVEN ]] || lines+=("export MARSCOM_INDEX_REF=$(printf '%q' "$INDEX_GIVEN")")
    if [[ -e $OWN/.git && -n $(git -C "$OWN" remote 2>/dev/null) ]]; then
        version_lines "git fetch" "git checkout ${1:0:12}" "${lines[@]}"
    else
        printf '  git clone %q mARScom-station-%s\n' "$GIT_BASE/mARScom-station.git" "${1:0:12}"
        printf '  cd mARScom-station-%s\n' "${1:0:12}"
        printf '  git checkout %s\n' "${1:0:12}"
        ((!${#lines[@]})) || printf '  %s\n' "${lines[@]}"
        printf '  scripts/install.sh%s\n' "${MARSCOM_GUIDED_RUN:+ --guided}"
    fi
}
version_refused() {  # version_refused PIN LAST_SENTENCE
    local head index=''
    head=$(own_head) || head=''
    [[ -n $INDEX_GIVEN || -z $head ]] || index=$(index_of "$head")
    echo "REFUSED: This folder and the version list are not of the same version."
    echo "  $2"
    echo "  This folder is $(own_name) of mARScom-station: $OWN"
    echo "  The version list names version ${1:0:12}."
    [[ -z $INDEX_GIVEN ]] || printf '  You gave this list with\n    MARSCOM_INDEX_REF=%s\n' "$INDEX_GIVEN"
    if [[ -n $index ]]; then
        echo "To install the version of this folder, type:"
        version_lines "export MARSCOM_INDEX_REF=$index"
        echo "To install the version that the list names, type:"
        version_of_list "$1"
        return 0
    fi
    echo "To install the version that the list names, type:"
    version_of_list "$1"
    [[ -z $INDEX_GIVEN ]] || return 0  # a folder with no version gets this choice too
    echo "To install the version of this folder, type this. Put the index version that"
    echo "came with your station version in place of INDEX_VERSION:"
    version_lines "export MARSCOM_INDEX_REF=INDEX_VERSION"
}
# Compare this folder with the version that the list names. The run goes on, or ends here with exit 2.
version_check() {  # version_check PIN [LAST_SENTENCE]
    local pin=$1 repo=$OWN text
    [[ -n $pin ]] || { say "Version: the version list names no version of mARScom-station. This folder is not compared."; return 0; }
    [[ $(own_head) != "$pin" ]] || return 0
    if ! own_has "$pin"; then
        if ((DRY)); then would "compare the files of this folder with mARScom-station version ${pin:0:12}"; return 0; fi
        version_repo
        repo=$VERSION_REPO
        net_get "the list of files of mARScom-station" git -C "$repo" fetch -q --depth=1 "$GIT_BASE/mARScom-station.git" "$pin"
    fi
    if same_files "$repo" "$pin"; then
        say "Version: this folder is $(own_name). The version list names version ${pin:0:12} of mARScom-station."
        say "  The files that the installer uses are the same. The run goes on."
    elif ((DRY)); then  # a dry run changes nothing and ends well: it says what a run does
        say "A run stops here: this folder is $(own_name), and the version list names version ${pin:0:12}."
    else
        text=$(version_refused "$pin" "${2:-Nothing was changed.}")
        say "$text" >&2
        [[ -z $LOG ]] || say "The log is $LOG" >&2
        rm -rf "$STATE/version-check" "$STATE/fresh-index"
        VERSION_REFUSED=1  # the same command is refused again: end_report does not offer it
        exit 2
    fi
}
# Before the first change: the version list that this run will use, and this folder. --fresh does this in fresh_pins.
version_gate() {
    local list=$SRC/mARScom/station-pins.txt pin sources=1
    ((EUID != 0)) || return 0  # stage 0 refuses
    if [[ -n $ONLY ]]; then ((ONLY >= 3)) || return 0; ((ONLY == 3)) || sources=0
    else ((TO >= 3)) || return 0; fi
    if [[ $STATION_SRC != "$OWN" ]]; then
        say "Version: this script is alone, with no mARScom-station folder, so it has no version of its own."
        say "  The station files come from the version list."
        return 0
    fi
    if ((sources)) && [[ -n ${MARSCOM_INDEX_REF-} || ! -f $list ]]; then
        if ((DRY)); then would "compare the version of this folder with the version list of the index"; return 0; fi
        if ! command -v git >/dev/null; then
            VERSION_LATE=1
            say "Version: git is not installed. This folder is compared with the version list after stage 3."
            return 0
        fi
        version_repo
        net_get "the version list" git -C "$VERSION_REPO" fetch -q --depth=1 "$GIT_BASE/mARScom.git" \
            "${MARSCOM_INDEX_REF:-main}"
        pin=$(git -C "$VERSION_REPO" show FETCH_HEAD:station-pins.txt 2>/dev/null | listed_station)
        VERSION_SKIP=$(git -C "$VERSION_REPO" show FETCH_HEAD:station-files.txt 2>/dev/null | other_files)
        # The stages take the very list that was compared.
        MARSCOM_INDEX_REF=$(git -C "$VERSION_REPO" rev-parse FETCH_HEAD) || die "The version list cannot be read."
        export MARSCOM_INDEX_REF
    else
        [[ -f $list ]] || return 0  # a later stage with no list: that stage refuses
        pin=$(listed_station "$list")
        VERSION_SKIP=$(other_files "$SRC/mARScom/station-files.txt")
    fi
    version_check "$pin"
    ((DRY)) || rm -rf "$STATE/version-check"
}
# --verify. Reads only, no network. Returns 1 when this folder is not of the version of the installed list, and leaves
# the cause in version.cause for the check of Station Setup.
version_verify() {
    local pin
    [[ $STATION_SRC == "$OWN" ]] || return 0
    pin=$(listed_station "$SRC/mARScom/station-pins.txt")
    VERSION_SKIP=$(other_files "$SRC/mARScom/station-files.txt")
    [[ -n $pin && $(own_head) != "$pin" ]] || return 0
    if ! own_has "$pin"; then
        echo "Version: this folder is $(own_name)."
        echo "The installed version list names version ${pin:0:12}."
        echo "  This folder does not hold that version, so the two are not compared."
        return 0
    fi
    ! same_files "$OWN" "$pin" || return 0
    { echo "The versions do not agree. This folder is $(own_name)."
      echo "The installed version list names version ${pin:0:12}."
      echo "To update the station, see \"Update a station\" in"
      echo "docs/operator-setup.md."
    } | tee "$STATE/version.cause"
    return 1
}

# ---- Stage 0: preflight ----

# Here, not with the receiver's file: it runs before stage 3 can have fetched that file.
receiver_preflight() {
    [[ -n $SDR_RUN || $SDR_ACCEPT == 1 ]] || return 0
    [[ -n $SDR_RUN ]] || die "--accept-sdrplay-licence needs --sdrplay-run FILE."
    ((SDR_ACCEPT)) || die "--sdrplay-run needs --accept-sdrplay-licence. Read the vendor's licence first."
    [[ -f $SDR_RUN ]] || die "The SDRplay installer file is not there."
    [[ $(sha256sum <"$SDR_RUN" | cut -d' ' -f1) == "$SDR_SHA" ]] ||
        die "The SDRplay installer file is not the pinned API 3.15.2 for Linux. Nothing was changed."
}

updates_preflight() {  # before the first change and before the first password question
    local name hint=''
    name=$(lock_holder)
    if [[ -n $name ]]; then
        [[ $name != "the Update Manager" ]] || hint=" It can also run as a small icon next to the clock."
        die "${name^} is open or at work.$hint Close it, or wait until it has ended. Then run the installer again. Nothing was changed."
    fi
    name=$(update_window)
    [[ -n $name ]] || return 0
    # No stop: on Linux Mint the Update Manager runs as a small icon after each login.
    [[ $name != "the Update Manager" ]] || hint=", also the small icon next to the clock"
    say ""
    say "NOTICE: ${name^} is running."
    say "Its window can open during the installation and take the keyboard. A password that you type then goes into that window."
    say "Close it now$hint. Never type your password into another window."
    say ""
}

check_0() {
    local id version
    ((EUID != 0)) || die "Do not run this script as root. Run it as the station user."
    ((DRY)) || updates_preflight  # before take_tx_start: that can ask for the password
    take_tx_start
    [[ $HOME =~ ^[A-Za-z0-9_./-]+$ ]] || die "The home folder path has a space or a special character. Use an account without one."
    # shellcheck source=/dev/null
    id=$(. /etc/os-release && echo "${ID-}") version=$(. /etc/os-release && echo "${VERSION_ID-}")
    case $id:$version in
        linuxmint:22.3|ubuntu:24.04) ;;
        *) die "This computer runs $id $version. The script accepts Linux Mint 22.3 and Ubuntu 24.04 only." ;;
    esac
    [[ $(uname -m) == x86_64 ]] || die "This computer is $(uname -m). The script accepts x86_64 only."
    [[ -d /run/systemd/system ]] || die "systemd does not run on this computer."
    command -v sudo >/dev/null || die "sudo is not installed."
    (($(df -Pk "$HOME" | awk 'NR==2 {print $4}') >= 3145728)) || die "Less than 3 GB is free in the home folder."
    ! systemctl cat appliance-core.service >/dev/null 2>&1 ||
        die "A system service appliance-core is on this computer. This script does not change it."
    if [[ ! -e $STATE/owns-core ]]; then
        [[ -z $(ls -A "$DATA" 2>/dev/null) ]] ||
            die "$DATA holds data that this script did not make. It is not changed. Move it away first."
        [[ ! -e $CONF && ! -e $BIN/appliance-core && ! -e $UNIT ]] ||
            die "A message core that this script did not install is here. It is not changed."
    fi
    [[ ! -e /srv/greybeard-store ]] || say "  /srv/greybeard-store is there. Nothing in it is changed or removed."
    receiver_preflight
    [[ -z $MELPE_SRC ]] || grep -qs gale_melpe_stream "$MELPE_SRC/CMakeLists.txt" ||
        die "--melpe-source: $MELPE_SRC holds no CMakeLists.txt of the MELPe stream library. Nothing was changed."
    # The values are checked here, before the first change.
    [[ -z $VALUES ]] || values check "$VALUES" "${PEERS[@]}" || die "The station values are refused. Nothing was changed."
}

# ---- The operator's own values (--station-files) ----

# Its output is kinds and counts only: no value, call or file content.
values() { station_py "$VALUES_PY" "$@"; }
station_py() {  # station_py SCRIPT ARG...
    local out rc script=$1
    shift
    command -v python3 >/dev/null || { say "  --station-files needs python3: run the script once without it first."; return 2; }
    [[ -f $script ]] || { say "  --station-files needs the whole mARScom-station checkout."; return 2; }
    # -I leaves the script's folder out of the path: station_radio.py imports station_values from it.
    out=$(python3 -IB -c 'import os, runpy, sys
sys.path.insert(0, os.path.dirname(sys.argv[1]))
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name="__main__")' "$script" "$@" 2>&1)
    rc=$?
    [[ -z $out ]] || say "$out"
    return "$rc"
}
# gale-rx has a start limit against a crash loop, and it counts this script's restarts too: later runs
# reached it and failed. The count is cleared first.
restart_rx() {  # restart_rx restart|try-restart
    ((DRY)) || sudo systemctl reset-failed gale-rx 2>/dev/null || true
    must sudo systemctl "$1" gale-rx
}
restart_both() {
    quiet "$BIN/appliance-core" --check-services "$TABLES/services"
    must systemctl --user restart appliance-core
    if no_radio_conf; then
        systemctl is-enabled -q gale-rx 2>/dev/null || return 0
        restart_rx restart
        local i  # the lock check reads the controller's own answer
        for ((i = 0; i < 60; i++)); do controller_answers && break; sleep 1; done
    else
        say "  New tables: the controller with a radio reads them at its next start. It is not restarted."
    fi
}
apply_values() {
    local rc i
    say "Station values"
    if ((DRY)); then would "set the values of the station values directory (tables, identity, book, channel plan, settings)"; return 0; fi
    [[ -x $BIN/appliance-core ]] || die "The message core is not installed. Run stage 4 first."
    if ((${REVIEW:-0})); then
        # This review contains private addresses. Keep it on the operator's terminal, outside the log.
        python3 -IB "$STATION_SRC/scripts/station_review.py" "$VALUES" "$STATE"
    else
        values tables "$VALUES" "$STATE" "${PEERS[@]}"
    fi
    rc=$?
    ((rc == 0 || rc == 10)) || die "The station tables were not installed."
    if ((rc == 10)); then restart_both; fi
    for ((i = 0; i < 60; i++)); do answers && break; sleep 1; done
    # A new database: what was set in the old one says nothing about this one.
    ((!FRESH)) || fresh_py state-aside "$STATE" || die "The value state was not set aside."
    values core "$VALUES" "$STATE" || die "The station values were not all set."
    ((!FRESH)) || fresh_py state-merge "$STATE" || die "The value state was not merged."
    APPLIED=1
    health_side
    radio_side
    tuner_side
}
# The limits of the idle CPU notice. Apart from the radio side, so that a later run can give them to a
# station whose radio side is installed. A sources checkout of an earlier version copies them in that step.
health_side() {
    [[ -f $VALUES/health/idle-cpu.json && -f $TREE/tools/radio_install.py ]] || return 0
    grep -q '^def health(' "$RADIO_PY" 2>/dev/null || return 0
    station_py "$RADIO_PY" health "$VALUES" "$STATE" "$TREE" || die "The health settings were not installed."
}

# ---- Stage 8, the radio side and the tuner, from the station values ----
# gale-key is installed and not enabled here: the first open of the PTT port raises both lines for a moment. The guided
# setup's "Make the station ready to transmit", and the DUMMY LOAD step of --fresh, enable and start it.

# "sudo -n true" first: "sudo -v" asks for a password when any rule of the user needs one (verifypw=all),
# although every command runs without one.
need_sudo() { sudo -n true 2>/dev/null || sudo -v || die "$1"; }

# The running controller's own answer: it has a radio.
radio_controller_answers() {
    python3 -I -c 'import json, socket, sys
s = socket.socket(socket.AF_UNIX)
s.settimeout(5)
s.connect(sys.argv[1])
s.sendall(b"{\"cmd\":\"status\"}\n")
r = json.loads(s.makefile().readline())
sys.exit(not (r.get("ok") is True and not r.get("no_radio")))' "$CTL" 2>/dev/null
}
radio_side() {
    local rc i
    [[ ! -e $STATE/radio-side.done ]] || return 0
    # A radio that someone else configured is not changed.
    [[ -e $STATE/radio-side.started ]] || ! radio_configured || return 0
    ! station_py "$RADIO_PY" transmitter "$VALUES" "$STATE" "$TREE" || need_sudo "The radio side needs sudo."
    if station_py "$RADIO_PY" head "$VALUES" "$STATE" "$TREE"; then
        [[ $(git -C "$SRC/phoenix_nest_mars" rev-parse HEAD 2>/dev/null) == "$DRAWS_PIN" ]] ||
            fetch phoenix_nest_mars "$DRAWS_PIN"
    fi
    DRAWS_SRC=$SRC/phoenix_nest_mars/stations/draws-pi station_py "$RADIO_PY" radio "$VALUES" "$STATE" "$TREE"
    rc=$?
    case $rc in
        0 | 11) return 0 ;;
        10) ;;
        *) die "The radio side was not installed." ;;
    esac
    must sudo systemctl daemon-reload
    restart_rx restart
    for ((i = 0; i < 60; i++)); do radio_controller_answers && break; sleep 1; done
    radio_controller_answers || die "The controller with the radio does not answer. See: journalctl -u gale-rx"
    record "$STATE/radio-side.done" "The radio side of this station was installed by scripts/install.sh."
}
# The controller serves SIS only to the message core's unit (docs/station-controller.md, "core-unit").
# Returns 10 when the line was added.
core_unit_side() {
    local rc
    if ! systemctl --user is-active -q appliance-core; then
        say "  The message core does not run: core-unit is not set in gale-rx.conf. Run again when it does."
        return 0
    fi
    station_py "$RADIO_PY" core-unit - "$STATE" "$TREE"
    rc=$?
    ((rc == 0 || rc == 10)) || die "core-unit was not set."
    return "$rc"
}
# A later run of an installed radio side: the program files of the checked-out version (the tree, the
# controller's and gale-key's copies), the controller's unit when nobody changed it by hand, and core-unit,
# then one restart of the controller. Settings, records and gale-key's state are not changed, and gale-key
# is never restarted.
radio_refresh() {
    local i rc stamp restart=0
    [[ -e $STATE/radio-side.done ]] || return 0
    stamp=$(radio_stamp)
    if [[ $(cat "$STATE/radio.stamp" 2>/dev/null) != "$stamp" || ! -d $TREE/tools ]]; then
        at_pin mARScom-modem && at_pin mARScom-link && at_pin mARScom-web && at_pin mARScom-harness || die "The sources are not there. Run stage 3 first."
        need_sudo "New program files of the radio side need sudo."
        say "  New program files: the controller's tree and copies are brought to this version."
        build_tree
        station_py "$RADIO_PY" code - "$STATE" "$TREE"
        rc=$?
        ((rc == 0 || rc == 10)) || die "The program files of the radio side were not updated."
        record "$STATE/radio.stamp" "$stamp"
        restart=1
    fi
    core_unit_side
    (($? != 10)) || restart=1
    ((restart)) || return 0
    need_sudo "A restart of the controller needs sudo."
    restart_rx try-restart
    systemctl is-active -q gale-rx || return 0
    for ((i = 0; i < 60; i++)); do radio_controller_answers && return 0; sleep 1; done
    die "The controller with the radio does not answer. See: journalctl -u gale-rx"
}
tuner_side() {
    local rc
    station_py "$RADIO_PY" tuner "$VALUES" "$STATE" "$TREE"
    rc=$?
    ((rc == 0 || rc == 10)) || die "The tuner was not installed."
    [[ -f $TUNER_UNIT ]] || return 0
    if [[ -e $STATE/tuner.enabled ]]; then
        ((rc == 10)) || return 0
        must systemctl --user daemon-reload
        # A daemon that the operator switched off stays off.
        ! systemctl --user is-enabled -q ldg-tuner || must systemctl --user try-restart ldg-tuner
        return 0
    fi
    must systemctl --user daemon-reload
    must systemctl --user enable ldg-tuner
    must systemctl --user restart ldg-tuner
    record "$STATE/tuner.enabled" "The tuner daemon was enabled by scripts/install.sh."
}

# ---- Stage 1: ModemManager, then no desktop and no unused services ----

mm_masked() { [[ $(systemctl is-enabled ModemManager.service 2>/dev/null) == masked ]]; }
unit_enabled() { [[ $(systemctl is-enabled "$1" 2>/dev/null) == enabled ]]; }
dm_active() { systemctl is-active -q display-manager.service; }
# True in a terminal of the desktop. (The DISPLAY of ssh -X has a host name before the colon.)
in_desktop() { [[ ${DISPLAY-} == :* || -n ${WAYLAND_DISPLAY-} ]]; }
desktop_off() {
    local u
    [[ $(systemctl get-default 2>/dev/null) == multi-user.target ]] || return 1
    in_desktop || ! dm_active || return 1
    for u in "${QUIET_UNITS[@]}"; do ! unit_enabled "$u" || return 1; done
}
# The state before the change. A unit that an earlier run recorded keeps its first entry.
before_off() {
    local u
    grep -qs '^target ' "$QUIET_RECORD" || echo "target $(systemctl get-default)"
    for u in "${QUIET_UNITS[@]}" display-manager.service; do
        ! grep -qs " $u\$" "$QUIET_RECORD" || continue
        ! unit_enabled "$u" || echo "enabled $u"
        ! systemctl is-active -q "$u" || echo "active $u"
    done
}
turn_off() {
    local u new enabled=() running=()
    say "  Turns off the desktop at start and the services that a station does not use. Undo: --undo-quiet."
    new=$(before_off)
    [[ -z $new ]] || record "$QUIET_RECORD" "$(cat "$QUIET_RECORD" 2>/dev/null; echo "$new")"
    [[ $(systemctl get-default) == multi-user.target ]] || must sudo systemctl set-default multi-user.target
    for u in "${QUIET_UNITS[@]}"; do
        if unit_enabled "$u"; then enabled+=("$u")
        elif systemctl is-active -q "$u"; then running+=("$u"); fi
    done
    if ((${#enabled[@]})); then must sudo systemctl disable --now "${enabled[@]}"; fi
    if ((${#running[@]})); then must sudo systemctl stop "${running[@]}"; fi
    dm_active || return 0
    if in_desktop; then
        say "  This runs in the desktop, so the desktop is not stopped. It goes away at the next start."
    else
        must sudo systemctl stop display-manager.service
        # An installed station screen has tty1: a login there would stop it (Conflicts=).
        systemctl is-enabled -q gale-kiosk 2>/dev/null || run sudo systemctl start getty@tty1.service
    fi
}
undo_quiet() {
    local kind what target='' enabled=() running=()
    [[ -f $QUIET_RECORD ]] || { say "Nothing to undo: this script has no record of a change."; return 0; }
    while read -r kind what; do
        case $kind in
            target) target=$what ;;
            enabled) enabled+=("$what") ;;
            active) running+=("$what") ;;
        esac
    done <"$QUIET_RECORD"
    [[ -z $target ]] || must sudo systemctl set-default "$target"
    if ((${#enabled[@]})); then must sudo systemctl enable "${enabled[@]}"; fi
    if ((${#running[@]})); then must sudo systemctl start "${running[@]}"; fi
    ((DRY)) || rm -f "$QUIET_RECORD"
    say "$( ((DRY)) && echo 'Dry run: nothing was changed.' || echo 'Put back. ModemManager stays masked.')"
}
check_1() { mm_masked && { ((KEEP)) || desktop_off; }; }
work_1() {
    if ! mm_masked; then
        must sudo systemctl mask ModemManager.service
        ! systemctl is-active -q ModemManager.service || must sudo systemctl stop ModemManager.service
    fi
    ((KEEP)) || desktop_off || turn_off
}

# ---- Stage 2: packages ----

missing_packages() {
    local p
    for p in "${PACKAGES[@]}"; do
        [[ $p == npm && -x /usr/bin/npm ]] && continue  # a NodeSource nodejs brings its own npm
        [[ $(dpkg-query -W -f='${db:Status-Status}' "$p" 2>/dev/null) == installed ]] || echo "$p"
    done
}
check_2() { [[ -z $(missing_packages) ]] && python3 -I -c 'import numpy, scipy, serial' 2>/dev/null; }
work_2() {
    local missing
    mapfile -t missing < <(missing_packages)
    ((${#missing[@]})) || die "The packages are installed, but python3 cannot import numpy, scipy and serial."
    apt_update
    apt_download --no-install-recommends "${missing[@]}"
    must "${APT[@]}" install -y --no-install-recommends "${missing[@]}"
}

# ---- Stage 3: sources at the index's pins ----

pin() {
    local sha
    sha=$(awk -v r="$1" '$1 == r {print $2}' "$SRC/mARScom/station-pins.txt" 2>/dev/null)
    [[ $sha =~ ^[0-9a-f]{40}$ ]] && echo "$sha" || echo "PIN-OF-$1"
}
at_pin() { [[ $(git -C "$SRC/$1" rev-parse HEAD 2>/dev/null) == "$(pin "$1")" ]]; }
clean() {
    [[ ! -d $SRC/$1/.git ]] || [[ -z $(git -C "$SRC/$1" status --porcelain -uno 2>/dev/null) ]] ||
        die "$SRC/$1 has local changes. This script does not change them."
}
fetch() {  # fetch REPO REF [download_source]
    clean "$1"
    [[ -d $SRC/$1/.git ]] || must git init -q "$SRC/$1"
    local get=(-C "$SRC/$1" fetch -q --depth=1 "$GIT_BASE/$1.git" "$2")
    if [[ -z ${3-} ]] || ((DRY)); then
        net_get "the sources of $1" "${3:-git}" "${get[@]}"
    elif ! download_try "$3" "${get[@]}"; then  # the index's helper tries by itself
        local net=0
        ! network_fault "$GIT_APT_NET" "$DOWNLOAD_OUT" || net=1
        download_failed "$net" "the sources of $1"
    fi
    must git -C "$SRC/$1" -c advice.detachedHead=false checkout -q --detach FETCH_HEAD
}
check_3() {
    local r
    [[ -z ${MARSCOM_INDEX_REF-} || -n $FETCHED ]] || return 1
    for r in "${REPOS[@]}"; do at_pin "$r" || return 1; done
}
work_3() {
    local r
    must mkdir -p "$SRC"
    if [[ -n ${MARSCOM_INDEX_REF-} || ! -f $SRC/mARScom/station-pins.txt ]]; then
        fetch mARScom "${MARSCOM_INDEX_REF:-main}"
    fi
    FETCHED=1
    for r in "${REPOS[@]}"; do
        at_pin "$r" || fetch "$r" "$(pin "$r")" download_source
    done
    ((DRY)) || log "index $(git -C "$SRC/mARScom" rev-parse HEAD)"
}

# An update of an installation: every download comes before the first source folder moves (scripts/install_fresh.sh).
# A first install has nothing to keep working, and a script that was copied alone has no install_fresh.sh of its own.
update_fetch() {
    ((!FRESH && !DRY)) && [[ $STATION_SRC == "$OWN" && -f $OWN/scripts/install_fresh.sh &&
        -f $SRC/mARScom/station-pins.txt ]] || return 0
    # shellcheck source=scripts/install_fresh.sh
    . "$OWN/scripts/install_fresh.sh"
    CURRENT=3 FETCHING=1
    fresh_fetch
    FETCHING=0
}

# ---- Stage 4: message core ----

core_pins() { echo "$(pin mARScom-apps) $(pin mARScom-network) $(pin mARScom-contracts)"; }
check_4() {
    [[ $(cat "$STATE/core.pins" 2>/dev/null) == "$(core_pins)" && -x $BIN/appliance-core && -x $BIN/appliance-cli && -f $UNIT ]]
}
work_4() {
    ((DRY)) || at_pin mARScom-apps || die "The sources are not there. Run stage 3 first."
    record "$STATE/owns-core" "The message core and its data on this account were made by scripts/install.sh."
    must rm -rf "$CORE"
    must python3 -IB "$SRC/mARScom-apps/assemble.py" "$SRC/mARScom-network" "$SRC/mARScom-contracts" "$CORE"
    ((DRY)) || say "  The build and its tests can take a long time. On a slow computer they can take hours."
    # Builds, runs ctest, installs into ~/.local and writes the settings file and the user unit.
    must sh "$CORE/packaging/install.sh"
    record "$STATE/core.pins" "$(core_pins)"
    record "$STATE/restart-needed" "A new core is installed."
}

# ---- Stage 5: web screen ----

check_5() {  # with the two field guides that the GUIDE screen opens
    [[ $(cat "$STATE/web.pin" 2>/dev/null) == "$(pin mARScom-web)" && -f $WEB/index.html &&
       -f $WEB/references/NIFOG-2.02-2025-01.pdf && -f $WEB/references/AUXFOG-1.1.pdf ]]
}
work_5() {
    ((DRY)) || at_pin mARScom-web || die "The sources are not there. Run stage 3 first."
    npm_ci "$SRC/mARScom-web"
    must npm --prefix "$SRC/mARScom-web" run build  # ends with scripts/check-offline.mjs
    must rm -rf "$WEB"
    must cp -r "$SRC/mARScom-web/dist" "$WEB"
    must mkdir -p "$WEB/references"
    must cp "$SRC/mARScom-web/docs/references/cisa/"{NIFOG-2.02-2025-01,AUXFOG-1.1}.pdf "$WEB/references/"
    record "$STATE/web.pin" "$(pin mARScom-web)"
}

# ---- Stage 6: settings, linger, start ----

settings() { printf '%s\n' "link = controller" "captures = $CAPTURES" "web-port = 4101" "web-root = $WEB"; }
settings_ok() {
    local line
    [[ -d $CAPTURES ]] || return 1
    while read -r line; do grep -qxF -- "$line" "$CONF" 2>/dev/null || return 1; done < <(settings)
}
lingering() { [[ $(loginctl show-user "$(id -un)" -p Linger --value 2>/dev/null) == yes ]]; }
core_status() { "$BIN/appliance-cli" status 2>/dev/null; }
http_ok() {
    python3 -I -c 'import sys, urllib.request
sys.exit(urllib.request.urlopen(sys.argv[1], timeout=5).status != 200)' "$URL" 2>/dev/null
}
answers() { systemctl --user is-active -q appliance-core && core_status >/dev/null && http_ok; }
check_6() {
    settings_ok && lingering && systemctl --user is-enabled -q appliance-core 2>/dev/null &&
        [[ ! -e $STATE/restart-needed ]] && answers
}
write_settings() {
    if ((DRY)); then
        would "write $CONF with these lines:"
        settings | sed 's/^/      /'
        return 0
    fi
    [[ -f $CONF && -f $EXAMPLE ]] || die "The message core is not installed. Run stage 4 first."
    # Change the file only while it is still the installer's example.
    diff -q <(grep -v '^tx-cmd' "$CONF") <(grep -v '^tx-cmd' "$EXAMPLE") >/dev/null ||
        die "$CONF was changed by hand. Set these lines in it, then run again:" "$(settings)"
    log "write $CONF: $(settings | paste -sd ';')"
    sed -E -e "s|^link *=.*|link = controller|" -e "s|^captures *=.*|captures = $CAPTURES|" \
        -e "s|^#? *web-port *=.*|web-port = 4101|" -e "s|^#? *web-root *=.*|web-root = $WEB|" \
        "$CONF" >"$CONF.new" || die "Cannot write $CONF.new"
    { chmod 600 "$CONF.new" && mv "$CONF.new" "$CONF"; } || die "Cannot write $CONF"
}
work_6() {
    local i
    must mkdir -p "$CAPTURES"
    settings_ok || write_settings
    lingering || must sudo loginctl enable-linger "$(id -un)"
    if ((!DRY)); then
        for ((i = 0; i < 30; i++)); do systemctl --user show-environment >/dev/null 2>&1 && break; sleep 1; done
    fi
    quiet "$BIN/appliance-core" --config "$CONF" --check
    must systemctl --user daemon-reload
    must systemctl --user enable appliance-core
    must systemctl --user restart appliance-core
    ((DRY)) && return 0
    rm -f "$STATE/restart-needed"
    for ((i = 0; i < 60; i++)); do answers && return 0; sleep 1; done
    say "  See: journalctl --user -u appliance-core"
}

# ---- Stage 7: the station screen on a monitor ----
# cage shows chromium full screen on tty1, as the system user gale-kiosk. The core does not change.

kiosk_unit() {
    cat <<EOF
# Made by scripts/install.sh, stage 7.
[Unit]
Description=$KIOSK_DESCRIPTION
Wants=dbus.socket systemd-logind.service
After=dbus.socket systemd-logind.service systemd-user-sessions.service getty@tty1.service plymouth-quit.service
Conflicts=getty@tty1.service
StartLimitIntervalSec=600
StartLimitBurst=5
OnFailure=gale-kiosk-fallback.service

[Service]
User=gale-kiosk
PAMName=gale-kiosk
StateDirectory=gale-kiosk
StateDirectoryMode=0700
Environment=LANG=C.UTF-8 HOME=/var/lib/gale-kiosk GALE_KIOSK_STATE=/var/lib/gale-kiosk
Environment=GALE_KIOSK_URL=$URL GALE_KIOSK_STOP_S=5
ExecStartPre=-+/usr/bin/chvt 1
ExecStart=$KIOSK_DIR/gale-kiosk-launch
KillMode=mixed
TimeoutStopSec=25
TTYPath=/dev/tty1
TTYReset=yes
TTYVHangup=yes
TTYVTDisallocate=yes
StandardInput=tty-fail
StandardOutput=journal
StandardError=journal
UtmpIdentifier=tty1
UtmpMode=user
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
}
kiosk_fallback() {
    cat <<EOF
# Made by scripts/install.sh, stage 7.
[Unit]
Description=A login on tty1 when the station screen gave up

[Service]
Type=oneshot
# OnFailure= runs after each crash. Act only when systemd has stopped its tries.
ExecStart=/bin/sh -c 'sleep 15; ! systemctl is-failed -q gale-kiosk || systemctl start --no-block getty@tty1'
EOF
}
# The unit of this script, or of the same steps done by hand. Another kiosk is not ours.
kiosk_ours() { grep -qsxF "Description=$KIOSK_DESCRIPTION" "$KIOSK_UNIT"; }
# A Linux Mint computer, or an apt that offers Mint's chromium.
mint_chromium() {
    # shellcheck source=/dev/null
    [[ $(. /etc/os-release && echo "${ID-}") == linuxmint ||
       $(apt-cache policy chromium 2>/dev/null | awk '/Candidate:/ {print $2}') == *linuxmint* ]]
}
# All questions and refusals of stage 7 come before the other stages start.
screen_plan() {
    local answer
    if [[ -z $SCREEN ]] && kiosk_ours; then SCREEN=monitor; fi
    if [[ -z $SCREEN && -t 0 && ! -e $NO_MONITOR ]] && ((!FRESH)); then
        printf '%s\n' "A monitor shows the station screen only, from the start of the computer." \
            "Ctrl+Alt+F2 gives a login."
        read -rp "Does this station have a monitor? [y/n] " answer
        [[ $answer != [yY]* ]] || SCREEN=monitor
        ((DRY)) || [[ $answer != [nN]* ]] || record "$NO_MONITOR" "no monitor"
    fi
    ((DRY)) || [[ $SCREEN != monitor ]] || rm -f "$NO_MONITOR"
    [[ $SCREEN == monitor ]] || return 0
    mint_chromium ||
        die "The monitor screen needs the chromium package of Linux Mint. Ubuntu's chromium is a snap stub."
    [[ ! -e $KIOSK_UNIT ]] || kiosk_ours || die "A kiosk that this script did not install is here. It is not changed."
}
installed() { [[ $(dpkg-query -W -f='${db:Status-Status}' "$1" 2>/dev/null) == installed ]]; }
kiosk_missing() {
    local p
    for p in cage chromium libpam-systemd; do installed "$p" || echo "$p"; done
    command -v chvt >/dev/null || echo kbd
    command -v ss >/dev/null || echo iproute2
    command -v pgrep >/dev/null || echo procps
}
kiosk_packages() {
    local missing=() plan
    mapfile -t missing < <(kiosk_missing)
    ((${#missing[@]})) || return 0
    apt_update
    if ((!DRY)); then
        [[ " ${missing[*]} " != *" chromium "* || $(apt-cache policy chromium | awk '/Candidate:/ {print $2}') == *linuxmint* ]] ||
            die "apt has no chromium package of Linux Mint. The monitor screen needs it."
        plan=$(apt-get -s install --no-upgrade "${missing[@]}") || die "apt cannot install: ${missing[*]}"
        ! grep -q '^Remv ' <<<"$plan" ||
            die "The install would remove packages: $(awk '/^Remv / {print $2}' <<<"$plan" | paste -sd ' ')"
    fi
    apt_download --no-upgrade "${missing[@]}"
    must sudo env DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=l NEEDRESTART_SUSPEND=1 \
        apt-get -o DPkg::Lock::Timeout=600 install -y --no-upgrade "${missing[@]}"
}
# The browser holds a connection to the core, and neither it nor cage listens on the network.
kiosk_shows() {
    local open listening
    open=$(sudo ss -tnpH state established 'dport = :4101') && listening=$(sudo ss -ltnpH) &&
        grep -q '"chromium' <<<"$open" && ! grep -qE '"(chromium|cage)' <<<"$listening"
}
# The connection holds: five looks in a row, 0.5 s apart (2 s), of at most twelve. The browser can lose it for a
# moment when it goes from its waiting page to the station page.
kiosk_holds() {
    local i good=0
    for ((i = 0; i < 12; i++)); do
        if kiosk_shows; then ((++good < 5)) || return 0; else good=0; fi
        sleep 0.5
    done
    return 1
}
put() {  # put FILE MODE: write standard input as root
    if ((DRY)); then cat >/dev/null; would "write $1"; return 0; fi
    log "write $1"
    sudo install -D -m "$2" /dev/stdin "$1" || die "Cannot write $1"
}
check_7() {
    local entry name place mode
    if [[ $SCREEN == none ]]; then
        ! kiosk_ours && [[ ! -e $KIOSK_DIR/record ]]
        return
    fi
    for entry in "${KIOSK_FILES[@]}"; do
        read -r name place mode <<<"$entry"
        cmp -s "$SRC/mARScom-web/kiosk/$name" "$place" || return 1
    done
    diff -q <(kiosk_unit) "$KIOSK_UNIT" >/dev/null 2>&1 &&
        diff -q <(kiosk_fallback) "$KIOSK_FALLBACK" >/dev/null 2>&1 &&
        systemctl is-enabled -q gale-kiosk 2>/dev/null && systemctl is-active -q gale-kiosk && kiosk_holds
}
kiosk_remove() {
    local entry name place mode record i
    record=$(cat "$KIOSK_DIR/record" 2>/dev/null)
    # With no record the steps were done by hand: a Mint computer had its login on tty1.
    [[ -n $record ]] || record=$'getty enabled\nuser made'
    if kiosk_ours; then
        must sudo systemctl disable --now gale-kiosk
        must sudo rm -f "$KIOSK_UNIT" "$KIOSK_FALLBACK"
        must sudo systemctl daemon-reload
    fi
    for entry in "${KIOSK_FILES[@]}"; do
        read -r name place mode <<<"$entry"
        must sudo rm -f "$place"
    done
    must sudo rm -rf /var/lib/gale-kiosk
    if grep -qx 'user made' <<<"$record" && getent passwd gale-kiosk >/dev/null; then
        run sudo loginctl terminate-user gale-kiosk || true  # its session can still be there
        for ((i = 0; i < 20; i++)); do run sudo userdel gale-kiosk && break; sleep 1; done
        ((DRY)) || ! getent passwd gale-kiosk >/dev/null || die "Cannot remove the user gale-kiosk."
    fi
    if grep -qx 'getty enabled' <<<"$record"; then must sudo systemctl enable getty@tty1.service; fi
    must sudo systemctl start getty@tty1.service
    must sudo rm -f "$KIOSK_DIR/record"
    run sudo rmdir --ignore-fail-on-non-empty "$KIOSK_DIR" /opt/gale
}
work_7() {
    local entry name place mode record='' i
    if [[ $SCREEN == none ]]; then
        kiosk_remove
        return
    fi
    if ((!DRY)); then
        at_pin mARScom-web && [[ -d $SRC/mARScom-web/kiosk ]] || die "The sources are not there. Run stage 3 first."
        answers || die "The screen does not answer on $URL. Run stages 4 to 6 first."
    fi
    kiosk_packages
    # What was there before the first change, for --screen none.
    if [[ ! -e $KIOSK_DIR/record ]]; then
        if kiosk_ours; then
            record=$'getty enabled\nuser made'
        else
            [[ $(systemctl is-enabled getty@tty1.service 2>/dev/null) != enabled ]] || record='getty enabled'
            getent passwd gale-kiosk >/dev/null || record+=$'\nuser made'
        fi
        echo "$record" | put "$KIOSK_DIR/record" 644
    fi
    getent passwd gale-kiosk >/dev/null || must sudo useradd --system --user-group --no-create-home \
        --home-dir /var/lib/gale-kiosk --shell /usr/sbin/nologin gale-kiosk
    for entry in "${KIOSK_FILES[@]}"; do
        read -r name place mode <<<"$entry"
        must sudo install -D -m "$mode" "$SRC/mARScom-web/kiosk/$name" "$place"
    done
    kiosk_unit | put "$KIOSK_UNIT" 644
    kiosk_fallback | put "$KIOSK_FALLBACK" 644
    must sudo systemctl daemon-reload
    must sudo systemctl disable getty@tty1.service
    must sudo systemctl enable gale-kiosk
    run sudo systemctl reset-failed gale-kiosk || true  # after it gave up
    must sudo systemctl restart gale-kiosk
    ((DRY)) && return 0
    for ((i = 0; i < 90; i++)); do kiosk_shows && return 0; sleep 1; done
    say "  See: sudo journalctl -u gale-kiosk"
}

# ---- Stage 8, first part: the station controller with no radio ----

# True when gale-rx.conf says radio = none, read as gale-rx reads it (the last line wins).
no_radio_conf() {
    [[ $(awk '{ sub(/#.*/, ""); i = index($0, "="); if (!i) next
                k = tolower(substr($0, 1, i - 1)); v = substr($0, i + 1); gsub(/[ \t\r]/, "", k)
                gsub(/^[ \t]+|[ \t\r]+$/, "", v); if (k == "radio") last = v }
              END { print last }' "$RX_CONF" 2>/dev/null) == none ]]
}
# A radio table, or a controller setting that names a radio: radio_install.py's or the operator's.
radio_configured() { [[ -e $TABLES/radios.json ]] || { [[ -e $RX_CONF ]] && ! no_radio_conf; }; }
# The running controller's own answer: it has no radio.
controller_answers() {
    python3 -I -c 'import json, socket, sys
s = socket.socket(socket.AF_UNIX)
s.settimeout(5)
s.connect(sys.argv[1])
s.sendall(b"{\"cmd\":\"status\"}\n")
r = json.loads(s.makefile().readline())
sys.exit(not (r.get("ok") is True and r.get("no_radio") is True))' "$CTL" 2>/dev/null
}
radio_stamp() {
    { pin mARScom-modem; pin mARScom-link; pin mARScom-web; pin mARScom-harness
      (cd "$STATION_SRC" && find tools plans scripts integration/tools/health_sample.py -type f ! -path '*/__pycache__/*' -print0 |
           LC_ALL=C sort -z | xargs -0 sha256sum); } 2>/dev/null | sha256sum | cut -d' ' -f1
}
rx_unit() {
    local user group uid
    user=$(id -un) group=$(id -gn) uid=$(id -u)
    printf '%s\n' "[Unit]" "Description=gale-rx: the station controller (scripts/install.sh; no radio connected)" \
        "After=local-fs.target" "StartLimitIntervalSec=600" "StartLimitBurst=5" "" \
        "[Service]" "User=$user" "Group=$group" "RuntimeDirectory=gale-rx" "RuntimeDirectoryMode=0700" \
        "Environment=GALE_RX_CONTROL_SOCKET=$CTL" "Environment=XDG_RUNTIME_DIR=/run/user/$uid" \
        "Environment=DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/$uid/bus" \
        "ExecStart=/usr/bin/python3 -I $TREE/tools/gale_rx.py run" \
        "Restart=on-failure" "RestartSec=30" "RestartPreventExitStatus=2" "TimeoutStopSec=20" "NoNewPrivileges=yes" \
        "" "[Install]" "WantedBy=multi-user.target"
}

# The services whose table and channel plan this script installs: every name in the station sources' plans.
shipped_services() {
    local f
    for f in "$STATION_SRC"/plans/{services,channels}/*.json; do
        [[ ! -e $f ]] || basename "$f" .json
    done | sort -u
}
# Every one of them has both its tables installed. No name at all is a missing table.
# A service's name for a person, from its table.
service_label() {
    local d
    for d in ${VALUES:+"$VALUES/services"} "$TABLES/services" "$STATION_SRC/plans/services"; do
        [[ ! -f $d/$1.json ]] || { python3 -I -c 'import json, sys; print(json.load(open(sys.argv[1]))["display_name"])' \
            "$d/$1.json" 2>/dev/null && return; }
    done
    echo "$1"
}
# Also the services that the operator added.
all_services() {
    local f
    { shipped_services
      for f in "$TABLES"/services/*.json ${VALUES:+"$VALUES"/services/*.json}; do
          [[ ! -e $f ]] || basename "$f" .json
      done; } | sort -u
}
# What the station files give and the station does not use. It holds calls: to the terminal only, never to the log.
not_in_use() { [[ ! -f $VALUES_PY ]] || python3 -IB "$VALUES_PY" not-in-use "$STATE"; }
tables_there() {
    local s names
    names=$(shipped_services)
    [[ -n $names ]] || return 1
    for s in $names; do
        [[ -f $TABLES/services/$s.json && -f $TABLES/channels/$s.json ]] || return 1
    done
}
check_8() {
    radio_configured && return 0
    no_radio_conf && [[ -f $TREE/tools/gale_rx.py && $(cat "$STATE/radio.stamp" 2>/dev/null) == "$(radio_stamp)" ]] &&
        tables_there &&
        diff -q <(rx_unit) "$RX_UNIT" >/dev/null 2>&1 &&
        systemctl is-enabled -q gale-rx 2>/dev/null && systemctl is-active -q gale-rx && controller_answers
}
build_tree() {
    local owner name target
    must rm -rf "$TREE"
    must mkdir -p "$TREE"
    must cp -r "$STATION_SRC/tools" "$STATION_SRC/plans" "$STATION_SRC/scripts" "$TREE/"
    [[ ! -f $IDLE_SRC ]] || must cp "$IDLE_SRC" "$TREE/tools/health_sample.py"
    if ((DRY)); then would "copy the modem, link, web and harness files that the index's station-files.txt names into $TREE"; return 0; fi
    while read -r owner name target; do
        must mkdir -p "$TREE/$(dirname "$target")"
        must cp "$SRC/mARScom-$owner/$name" "$TREE/$target"
    done < <(awk '(($1 == "modem" || $1 == "link") && $3 ~ /^(tools|plans|scripts)\//) ||
                  ($1 == "web" && $3 ~ /^tools\/(agent_walk|gale_ctl|gale_msg|gale_sheet)\.py$/) ||
                  ($1 == "harness" && $3 ~ /^tools\/((ale_leg|emcon_leg|first_send_live|frontend_leg|harness|harness_paths|harness_preflight|run_record|standing_leg|station_read)\.py|harness_targets\.json)$/)' "$SRC/mARScom/station-files.txt")
    for name in content_check sis gale_msg gale_ctl agent_walk gale_sheet harness station_read; do
        [[ -f $TREE/tools/$name.py ]] || die "The controller's files are not complete."
    done
}
# messages.module names a service's message rules. A table with no column that is byte for byte a version
# published without it gets the module of its row in plans/services-before-module.txt: it is ours, not the
# operator's. No other table is changed; for each one with no column, the operator is told.
table_has_module() {
    python3 -I -c 'import json, sys; sys.exit(0 if "module" in json.load(open(sys.argv[1]))["messages"] else 1)' "$1"
}
name_modules() {
    local t n new sum module published rows=$STATION_SRC/plans/services-before-module.txt
    [[ -r $rows ]] || die "The list of published service tables is not there: $rows"
    for t in "$TABLES"/services/*.json; do
        [[ -e $t ]] || continue
        table_has_module "$t" && continue
        n=$(basename "$t")
        sum=$(sha256sum "$t" | cut -d' ' -f1)
        module=$(awk -v s="$sum" -v f="$n" '!/^#/ && $1 == s && $2 == f { print $3; exit }' "$rows")
        if [[ -n $module ]]; then
            new=$STATE/$n
            python3 -IB -c 'import sys
sys.path.insert(0, sys.argv[1])
import station_values as sv
open(sys.argv[3], "wb").write(sv.named_table(open(sys.argv[2], "rb").read(), sys.argv[4]))' \
                "$STATION_SRC/scripts" "$t" "$new" "$n" || die "Cannot add messages.module to $t."
            must sudo install -m 644 "$new" "$t"
            record "$STATE/restart-needed" "A service table names its message rules."
            CHANGED=1
            say "  $t: messages.module is now \"$module\"."
        else
            say "  $t has no messages.module, so it keeps the message rules that it had before. You can set messages.module as docs/services.md tells."
            published=$(awk -v f="$n" '!/^#/ && $2 == f { print $3; exit }' "$rows")
            [[ -z $published ]] || say "  $t is your own version, so it is not changed. The published one uses \"$published\"."
        fi
    done
}
work_8() {
    local i user group table names new_tables=0
    user=$(id -un) group=$(id -gn)
    if ((!DRY)); then
        at_pin mARScom-modem && at_pin mARScom-link && at_pin mARScom-web && at_pin mARScom-harness || die "The sources are not there. Run stage 3 first."
        grep -q '"radio": ""' "$STATION_SRC/tools/gale_rx.py" 2>/dev/null ||
            die "$STATION_SRC has no controller that runs with no radio. Run this script from a current mARScom-station checkout."
        [[ -e $STATE/owns-radio || ! -e $RX_UNIT ]] || die "A controller that this script did not install is here. It is not changed."
        [[ -x $BIN/appliance-core ]] || die "The message core is not installed. Run stage 4 first."
    fi
    record "$STATE/owns-radio" "The station controller on this computer was installed by scripts/install.sh."
    build_tree
    getent group gale-ptt >/dev/null || must sudo groupadd --system gale-ptt
    must sudo install -d -m 755 /var/lib/gale-rx
    must sudo install -d -m 700 -o "$user" -g "$group" /var/lib/gale-rx/outbox
    must install -d -m 700 "$GALE_DATA"
    names=$(shipped_services)
    ((DRY)) || [[ -n $names ]] || die "No service table is in $STATION_SRC/plans."
    for table in $(for i in $names; do echo "services/$i.json channels/$i.json"; done); do
        [[ -e $TABLES/$table ]] && continue  # an operator's table is kept
        must sudo install -D -m 644 "$STATION_SRC/plans/$table" "$TABLES/$table"
        new_tables=1
    done
    if ! no_radio_conf; then
        record "$RX_CONF" "radio = none"
        must chmod 600 "$RX_CONF"
    fi
    if ((DRY)); then
        would "write $RX_UNIT"
    else
        rx_unit >"$STATE/gale-rx.service" || die "Cannot write $STATE/gale-rx.service"
    fi
    must sudo install -m 644 "$STATE/gale-rx.service" "$RX_UNIT"
    must sudo systemctl daemon-reload
    must sudo systemctl enable gale-rx
    restart_rx restart
    # The core reads the service tables at its start.
    ((new_tables)) && record "$STATE/restart-needed" "New service tables are installed."
    if [[ -e $STATE/restart-needed ]]; then
        quiet "$BIN/appliance-core" --check-services "$TABLES/services"
        must systemctl --user restart appliance-core
    fi
    ((DRY)) && return 0
    record "$STATE/radio.stamp" "$(radio_stamp)"
    for ((i = 0; i < 60; i++)); do
        controller_answers && answers && { rm -f "$STATE/restart-needed"; return 0; }
        sleep 1
    done
    say "  See: journalctl -u gale-rx"
}

# ---- Stage 9: the records folder, the station health and the time source ----

STORE=/srv/greybeard-store
STORE_DISK=/var/lib/greybeard-store  # the folder on the internal disk, when there is no records disk
STORE_UNIT=/etc/systemd/system/'srv-greybeard\x2dstore.mount'
HEALTH_DIR=$HOME/.local/share/greybeard-ale/health
GPS_OUT=$HOME/.local/share/greybeard-ale/gps
USER_UNITS=$HOME/.config/systemd/user
TIME_CONF=/etc/chrony/conf.d/greybeard-timesync.conf
STORE_PACKAGES=(bindfs fuse3)
declare -a NOTES=()
note() { [[ " ${NOTES[*]} " == *"$1"* ]] || NOTES+=("$1"); }

# bindfs, not a plain bind mount: gale-rx takes a store only when os.path.ismount says so, and that
# is false for a bind mount of a folder of the same disk.
store_unit() {
    printf '%s\n' "[Unit]" "Description=mARScom records folder on the internal disk (scripts/install.sh)" "" \
        "[Mount]" "What=$STORE_DISK" "Where=$STORE" "Type=fuse.bindfs" "Options=noexec,nosuid,nodev" "" \
        "[Install]" "WantedBy=local-fs.target"
}
store_is_ours() { [[ -e $STATE/owns-store ]] && diff -q <(store_unit) "$STORE_UNIT" >/dev/null 2>&1; }
# external: a records disk is mounted there. ours: the folder mount of this script. blocked: not to
# be touched (the reason is printed after the colon). absent: nothing is there.
store_kind() {
    if store_is_ours; then echo ours
    elif mountpoint -q "$STORE"; then echo external
    elif [[ -e $STORE_UNIT ]] || [[ -n $(findmnt --fstab -n "$STORE" 2>/dev/null) ]]; then
        echo "blocked: a records disk is set up for $STORE but is not mounted"
    elif [[ -e $STORE && ! -d $STORE ]] || [[ -n $(ls -A "$STORE" 2>/dev/null) ]]; then
        echo "blocked: $STORE holds files and is not a mounted disk"
    else echo absent; fi
}
terminal_dir() { echo "$STORE/greybeard-ale/$(hostname -s)"; }
store_ok() {
    local kind
    kind=$(store_kind)
    case $kind in
        blocked:*) note "${kind#blocked: }"; return 0 ;;
        absent) return 1 ;;
        ours) mountpoint -q "$STORE" && systemctl is-enabled -q "${STORE_UNIT##*/}" 2>/dev/null || return 1 ;;
    esac
    [[ -d $(terminal_dir) ]] || { [[ ,$(findmnt -n -o OPTIONS "$STORE"), == *,ro,* ]] &&
        { note "$STORE is mounted read-only"; return 0; }; return 1; }
    [[ -w $(terminal_dir) ]] || note "the station user cannot write $(terminal_dir | sed "s|$(hostname -s)\$|HOST|"); it is not changed"
    [[ ,$(findmnt -n -o OPTIONS "$STORE"), == *,noexec,* ]] || note "the records disk is mounted without noexec"
    return 0
}
work_store() {
    local kind user group top
    user=$(id -un) group=$(id -gn) top=$STORE/greybeard-ale
    kind=$(store_kind)
    [[ $kind != blocked:* ]] || return 0
    if [[ $kind != external ]]; then
        install_packages "${STORE_PACKAGES[@]}"
        record "$STATE/owns-store" "The records folder mount on this computer was made by scripts/install.sh."
        must sudo install -d -m 755 "$STORE_DISK" "$STORE"
        if ((DRY)); then would "write $STORE_UNIT"; else store_unit >"$STATE/store.mount" || die "Cannot write $STATE/store.mount"; fi
        must sudo install -m 644 "$STATE/store.mount" "$STORE_UNIT"
        must sudo systemctl daemon-reload
        must sudo systemctl enable --now "${STORE_UNIT##*/}"
    fi
    # Only the missing folders of this station. What is there keeps its owner and mode.
    [[ -d $top ]] || must sudo mkdir -m 755 "$top"
    if [[ ! -d $(terminal_dir) ]]; then
        must sudo mkdir -m 750 "$(terminal_dir)"
        must sudo chown "$user:$group" "$(terminal_dir)"
    fi
}

install_packages() {
    local p missing=()
    for p in "$@"; do
        [[ $(dpkg-query -W -f='${db:Status-Status}' "$p" 2>/dev/null) == installed ]] || missing+=("$p")
    done
    ((${#missing[@]})) || return 0
    apt_update
    apt_download --no-install-recommends "${missing[@]}"
    must "${APT[@]}" install -y --no-install-recommends "${missing[@]}"
}

# A settings line of the core, added once. A value that the operator set is kept.
core_setting() {  # KEY VALUE
    [[ -f $CONF ]] || return 0
    grep -qE "^$1 *=" "$CONF" && return 0
    if ((DRY)); then would "add to $CONF: $1 = $2"; return 0; fi
    log "add to $CONF: $1"
    printf '%s = %s\n' "$1" "$2" >>"$CONF" || die "Cannot write $CONF"
    record "$STATE/restart-needed" "A new core setting."
}
core_setting_there() { [[ ! -f $CONF ]] || grep -qE "^$1 *=" "$CONF"; }

health_service() {
    printf '%s\n' "[Unit]" "Description=mARScom station health, with the records store (scripts/install.sh)" "" \
        "[Service]" "Type=oneshot" \
        "ExecStart=/usr/bin/python3 -I $TREE/tools/station_health.py $(health_args)" \
        "SuccessExitStatus=3" "Nice=10"
}
health_timer() {
    printf '%s\n' "[Unit]" "Description=mARScom station health every 5 min" "" \
        "[Timer]" "OnActiveSec=10s" "OnCalendar=*:0/5" "AccuracySec=30s" "" "[Install]" "WantedBy=timers.target"
}
health_tools() { [[ -f $TREE/tools/ale_health.py && -f $TREE/tools/station_health.py ]]; }
health_ok() {
    if ! health_tools && ((!DRY)); then note "no station health: the controller's files are not there"; return 0; fi
    diff -q <(health_service) "$USER_UNITS/marscom-health.service" >/dev/null 2>&1 &&
        diff -q <(health_timer) "$USER_UNITS/marscom-health.timer" >/dev/null 2>&1 &&
        systemctl --user is-enabled -q marscom-health.timer 2>/dev/null &&
        systemctl --user is-active -q marscom-health.timer && core_setting_there health-file
}
user_unit() {  # NAME FUNCTION
    if ((DRY)); then would "write $USER_UNITS/$1"; return 0; fi
    log "write $USER_UNITS/$1"
    "$2" >"$USER_UNITS/$1" || die "Cannot write $USER_UNITS/$1"
}
work_health() {
    ((DRY)) || health_tools || return 0
    must mkdir -p "$USER_UNITS" "$HEALTH_DIR"
    user_unit marscom-health.service health_service
    user_unit marscom-health.timer health_timer
    core_setting health-file "$HEALTH_DIR/health.json"
    must systemctl --user daemon-reload
    must systemctl --user enable marscom-health.timer
    must systemctl --user restart marscom-health.timer
}

# The idle CPU notice (stage 9): a sample once a minute by a timer, no daemon. The sampler reads the
# station's limits file and writes the notice that the core shows. With no valid limits file, or with an
# activity source of that file that does not answer, it raises no notice. The sampler has no default limits.
IDLE_LIMITS=$HOME/.config/greybeard-ale/idle-cpu.json
IDLE_OUT=$HOME/.local/state/greybeard-health/idle-cpu.json  # tools/idle_cpu_leg.py reads it there
idle_service() {
    printf '%s\n' "[Unit]" "Description=mARScom idle CPU sample (scripts/install.sh)" "" \
        "[Service]" "Type=oneshot" \
        "ExecStart=/usr/bin/python3 -I $TREE/tools/health_sample.py sample --idle-cpu-settings $IDLE_LIMITS --idle-cpu-output $IDLE_OUT" \
        "Nice=19" "IOSchedulingClass=idle" "CPUQuota=10%" "MemoryMax=64M" "TimeoutStartSec=30s"
}
idle_timer() {
    printf '%s\n' "[Unit]" "Description=mARScom idle CPU sample once a minute" "" \
        "[Timer]" "OnCalendar=*:*:00" "AccuracySec=5s" "" "[Install]" "WantedBy=timers.target"
}
idle_ok() {
    if [[ ! -f $IDLE_SRC ]]; then note "no idle CPU notice: the mARScom-station sources here have no sampler"; return 0; fi
    if [[ ! -f $TREE/tools/gale_rx.py ]] && ((!DRY)); then note "no idle CPU notice: the controller's files are not there"; return 0; fi
    cmp -s "$IDLE_SRC" "$TREE/tools/health_sample.py" &&
        diff -q <(idle_service) "$USER_UNITS/greybeard-health.service" >/dev/null 2>&1 &&
        diff -q <(idle_timer) "$USER_UNITS/greybeard-health.timer" >/dev/null 2>&1 &&
        systemctl --user is-enabled -q greybeard-health.timer 2>/dev/null &&
        systemctl --user is-active -q greybeard-health.timer && core_setting_there idle-cpu-file
}
work_idle() {
    [[ -f $IDLE_SRC ]] || return 0
    if ((!DRY)); then [[ -f $TREE/tools/gale_rx.py ]] || return 0; fi
    must mkdir -p "$USER_UNITS" "$TREE/tools"
    cmp -s "$IDLE_SRC" "$TREE/tools/health_sample.py" || must cp "$IDLE_SRC" "$TREE/tools/health_sample.py"
    user_unit greybeard-health.service idle_service
    user_unit greybeard-health.timer idle_timer
    core_setting idle-cpu-file "$IDLE_OUT"
    must systemctl --user daemon-reload
    must systemctl --user enable greybeard-health.timer
    must systemctl --user restart greybeard-health.timer
}
# Why the installed sampler cannot raise a notice now, as a note, and the test units that are not on this
# computer, as plain lines. Read only; of the file's values only those unit names are printed.
idle_report() {
    local why out line
    [[ -f $TREE/tools/health_sample.py ]] || return 0
    out=$(python3 -IB -c 'import sys
sys.path.insert(0, sys.argv[1])
import health_sample as hs
try:
    config = hs.station_settings(sys.argv[2])
except FileNotFoundError:
    sys.exit(print("why there is no limits file ~/.config/greybeard-ale/idle-cpu.json"))
except (OSError, ValueError) as e:
    sys.exit(print(f"why the limits file is not valid: {e}"))
why = {"controller": "the controller does not answer on controller_socket",
       "tests": "systemd cannot give the state of a unit of test_units",
       "keyer": "gale-key does not answer on key_socket"}
activity = hs.read_activity(config)
for unit in (activity["tests"] or {}).get("absent", ()):
    print(hs.absent_line(unit))
print("why " + ", ".join(why[k] for k, v in activity.items() if v is None))' \
        "$TREE/tools" "$IDLE_LIMITS" 2>/dev/null) || return 0
    while IFS= read -r line; do
        case $line in
            'why ') ;;
            'why '*) why=${line#why }; note "the idle CPU notice cannot be raised: $why" ;;
            ?*) say "  $line" ;;
        esac
    done <<<"$out"
}

# The operator's local time server: DIR/chrony/timesync.conf of the station values, checked by
# station_values.py before the first change. Without it chrony keeps the internet pools of its own
# settings, which stay as the fallback.
time_values() { [[ -n $VALUES ]] && echo "$VALUES/chrony/timesync.conf"; }
time_ok() {
    local f
    f=$(time_values)
    [[ $(dpkg-query -W -f='${db:Status-Status}' chrony 2>/dev/null) == installed ]] &&
        systemctl is-enabled -q chrony 2>/dev/null && systemctl is-active -q chrony || return 1
    [[ -z $f || ! -f $f ]] || cmp -s "$f" "$TIME_CONF"
}
work_time() {
    local f
    f=$(time_values)
    if [[ $(dpkg-query -W -f='${db:Status-Status}' systemd-timesyncd 2>/dev/null) == installed ]]; then
        record "$STATE/undo-time" "Time was kept by systemd-timesyncd. Undo: sudo apt-get install -y systemd-timesyncd (removes chrony); sudo systemctl enable --now systemd-timesyncd; sudo rm -f $TIME_CONF"
    fi
    install_packages chrony  # removes systemd-timesyncd
    if [[ -n $f && -f $f ]] && ! cmp -s "$f" "$TIME_CONF"; then
        must sudo install -D -m 644 "$f" "$TIME_CONF"
        must sudo systemctl restart chrony
    fi
    must sudo systemctl enable --now chrony
}

# The GPS PPS board: an Arduino UNO R4 Minima with firmware/gps_pps_r4. No firmware is uploaded.
# MARSCOM_GPS_PORT names a port for tests; it must still answer as the firmware does.
gps_port() {
    local p
    for p in ${MARSCOM_GPS_PORT:-/dev/serial/by-id/usb-Arduino_UNO_R4_Minima_*-if00}; do
        [[ -e $p ]] && { echo "$p"; return 0; }
    done
    return 1
}
gps_answers() {
    sudo python3 -I -c 'import serial, sys, time
s = serial.Serial(sys.argv[1], 115200, timeout=0.5, write_timeout=2)
end = time.time() + 6
while time.time() < end:
    s.write(b"V\n")
    for _ in range(20):
        if s.readline().startswith(b"I gps_pps_r4"):
            sys.exit(0)
        if time.time() > end:
            break
sys.exit(1)' "$1" 2>/dev/null
}
gps_unit() {
    local port=${MARSCOM_GPS_PORT:+ --port $MARSCOM_GPS_PORT}
    printf '%s\n' "[Unit]" "Description=mARScom GPS PPS clock check (tools/gps_pps.py; scripts/install.sh)" "" \
        "[Service]" "ExecStart=/usr/bin/python3 -I $TREE/tools/gps_pps.py --out-dir $GPS_OUT --quiet$port" \
        "Nice=19" "Restart=on-failure" "RestartSec=30" "" "[Install]" "WantedBy=default.target"
}
# The unit is there and, when it is enabled, running or restarting. Without the board it stays off.
GPS_STATE='' GPS_SILENT=0
gps_ok() {
    ((!GPS_SILENT)) || { GPS_STATE="GPS reader off"; return 0; }
    if [[ ! -f $TREE/tools/gps_pps.py ]] && ((!DRY)); then GPS_STATE="no controller files"; return 0; fi
    diff -q <(gps_unit) "$USER_UNITS/gps-pps.service" >/dev/null 2>&1 && core_setting_there gps-status || return 1
    if systemctl --user is-enabled -q gps-pps 2>/dev/null; then GPS_STATE="GPS reader on"; return 0; fi
    ! gps_port >/dev/null || return 1
    GPS_STATE="no GPS board: reader installed and off"
}
work_gps() {
    local port
    if ((!DRY)); then [[ -f $TREE/tools/gps_pps.py ]] || return 0; fi
    must mkdir -p "$USER_UNITS" "$GPS_OUT"
    user_unit gps-pps.service gps_unit
    core_setting gps-status "$GPS_OUT/status.json"
    must systemctl --user daemon-reload
    port=$(gps_port) || return 0
    if ((DRY)); then would "ask the board on $port who it is"; return 0; fi
    if ! gps_answers "$port"; then
        note "a UNO R4 is there but does not answer as firmware/gps_pps_r4: flash it, then run again"
        GPS_SILENT=1
        return 0
    fi
    if [[ " $(id -nG "$(id -un)") " != *" dialout "* ]]; then
        must sudo usermod -aG dialout "$(id -un)"
        note "GPS: restart the computer, so that the reader may open the board"
    fi
    must systemctl --user enable gps-pps
    must systemctl --user restart gps-pps
}

check_9() {
    local ok=0
    receiver_possible
    store_ok || ok=1
    receiver_ok || ok=1
    health_ok || ok=1
    idle_ok || ok=1
    time_ok || ok=1
    gps_ok || ok=1
    modems_ok || ok=1
    melpe_ok || ok=1
    [[ ! -e $STATE/restart-needed ]] || ok=1
    return "$ok"
}
work_9() {
    store_ok || work_store
    modems_ok || work_modems  # before the receiver: its engine looks for them at its start
    melpe_ok || work_melpe  # before the receiver: it copies the controller's tree
    receiver_ok || work_receiver  # before the health unit: it names what is installed
    health_ok || work_health
    idle_ok || work_idle
    time_ok || work_time
    gps_ok || work_gps
    if [[ -e $STATE/restart-needed && -x $BIN/appliance-core ]]; then
        quiet "$BIN/appliance-core" --config "$CONF" --check
        must systemctl --user restart appliance-core
        ((DRY)) || rm -f "$STATE/restart-needed"
    fi
}

# ---- Stage 9's other files ----
# The receiver and the modem programs are two files of the Station checkout: the one that holds this script, or,
# for a script that was downloaded alone, the one that stage 3 fetches (STATION_SRC). Before stage 3, and where
# the pin has no such file, the part is manual: these stand-ins are replaced when the file is read.

RECV=$HOME/greybeard-ale SDR_UNIT=/etc/systemd/system/sdrplay.service
no_part() { note "$1: not installed. The mARScom-station sources here have no scripts/$2"; }
receiver_ok() { no_part "SDR receiver" install_receiver.sh; }
modems_ok() { no_part "modem programs" install_modems.sh; }
modem_files() { :; }
receive_only_unit() { return 1; }
appa_unit_ours() { return 1; }
melpe_ok() { [[ -z $MELPE_SRC ]] || no_part "MELPe voice" install_modems.sh; }
work_melpe() { :; }
health_args() { echo "--dir $TREE --out $HEALTH_DIR --store $STORE --no-scanner"; }

RECEIVER_PART=0
load_parts() {
    if [[ -f $STATION_SRC/scripts/install_receiver.sh ]]; then
        # shellcheck source=scripts/install_receiver.sh
        . "$STATION_SRC/scripts/install_receiver.sh"
        RECEIVER_PART=1
    fi
    if [[ -f $STATION_SRC/scripts/install_modems.sh ]]; then
        # shellcheck source=scripts/install_modems.sh
        . "$STATION_SRC/scripts/install_modems.sh"
    fi
}
receiver_possible() {
    [[ -z $MELPE_SRC || -f $STATION_SRC/scripts/install_modems.sh ]] || ((DRY)) ||
        die "--melpe-source cannot be honoured: the mARScom-station sources here have no scripts/install_modems.sh. Run this script from a current mARScom-station checkout."
    [[ -z $SDR_RUN ]] || ((RECEIVER_PART || DRY)) ||
        die "--sdrplay-run cannot be honoured: the mARScom-station sources here have no scripts/install_receiver.sh. The SDRplay driver was not installed. Run without the option, or run this script from a current mARScom-station checkout."
}
load_parts

# ---- The record of the install (--verify) ----

# Pins, checksums of installed files and units. No value of the operator: no settings file, table,
# time server or station file.
installed_record() {
    local r u
    for r in "${REPOS[@]}"; do printf 'pin %s %s\n' "$r" "$(git -C "$SRC/$r" rev-parse HEAD 2>/dev/null || echo none)"; done
    { find "$TREE/tools" "$TREE/plans" "$TREE/scripts" "$WEB" -type f ! -path '*/__pycache__/*' -print0 2>/dev/null
      for u in "$BIN/appliance-core" "$BIN/appliance-cli" "$UNIT" "$RX_UNIT" "$STORE_UNIT" \
               "$USER_UNITS"/{marscom,greybeard}-health.{service,timer} "$USER_UNITS/gps-pps.service" \
               "$KIOSK_UNIT" "$KIOSK_FALLBACK" "$KIOSK_DIR"/* \
               "$USER_UNITS"/ale-{scan,engine,lqa,catchup}.service "$USER_UNITS/ale-catchup.timer" "$SDR_UNIT" "$RECV"/scripts/*.{sh,py} "$RECV"/build/ale-{scan,engine} \
               "$TUNER_UNIT" /etc/udev/rules.d/99-greybeard-*.rules /etc/systemd/system/run-greybeard-tx.mount \
               /etc/systemd/system/gale-key*.service /etc/systemd/system/gale-{key,rx}.service.d/*.conf \
               /etc/systemd/system/gale-{rtp-send,live-110a,live-110d,appa-tx}.service; do
          [[ -f $u ]] && printf '%s\0' "$u"
      done
      modem_files | while read -r u; do [[ ! -f $u ]] || printf '%s\0' "$u"; done
    } | LC_ALL=C sort -z | xargs -0 -r sha256sum | sed -E "s|  $HOME/|  ~/|" | sed 's/^/file /'
    for u in gale-rx.service "${STORE_UNIT##*/}" chrony.service gale-kiosk.service gale-key.service gale-key-approver.service gale-appa-tx.service run-greybeard-tx.mount; do
        printf 'unit %s %s\n' "$u" "$(systemctl is-enabled "$u" 2>/dev/null || true)"
    done
    for u in appliance-core.service marscom-health.timer greybeard-health.timer gps-pps.service ldg-tuner.service ale-lqa.service ale-catchup.timer; do
        printf 'unit-user %s %s\n' "$u" "$(systemctl --user is-enabled "$u" 2>/dev/null || true)"
    done
}
save_record() {
    local new
    new=$(installed_record)
    (umask 077; printf '%s\n' "$new" >"$STATE/installed.record") || say "  Cannot write the install record."
    log "write $STATE/installed.record"
}
verify() {
    local bad=0
    rm -f "$STATE/version.cause"
    [[ -f $STATE/installed.record ]] || { echo "No record of an install. Run scripts/install.sh first." >&2; return 2; }
    not_in_use || bad=1
    version_verify || bad=1
    if diff <(cat "$STATE/installed.record") <(installed_record) >"$STATE/verify.diff"; then
        if ((bad)); then echo "Verify: FAILED. The cause is above."
        else echo "Verify: the installed files and units match the record."; fi
        return "$bad"
    fi
    echo "Verify: differences (< recorded, > now):"
    grep '^[<>]' "$STATE/verify.diff"
    return 1
}

# ---- What could transmit, at the start and at the end ----
# A station in service can be set up to transmit (docs/gale-tx.md). A run must not fail for that, and must not make it
# looser: stage 0 reads the state, stage 10 reads it again. One fact a line: a later line that the start had not is
# looser. A marker's line has its content's hash. Reads only.

# gale-key's and the controller's own answers, and the Pi's tx-enabled file where it answers.
TX_PY=$(cat <<'PY'
import json, os, socket, sys, time
table, key, rx, scripts = sys.argv[1:]


def ask(path, service=None):
    for attempt in range(60):
        try:
            with socket.socket(socket.AF_UNIX) as s:
                s.settimeout(30)
                s.connect(path)
                s.sendall(b'{"cmd":"status"}\n')
                r = json.loads(s.makefile("r", encoding="utf-8").readline())
            break
        except OSError:  # after a restart the socket takes a moment
            if attempt == 59:
                raise
            time.sleep(1)
    assert r["ok"] is True and (service is None or r["service"] == service)
    return r


def grants(r):
    for g in r.get("grants", []):
        print("grant", g.get("service"), g.get("mode")) if isinstance(g, dict) else print("grant", g)


if key == "1":
    r = ask("/run/gale-key/key.sock", "gale-key")
    if r["keyed"] is not False:
        print("keyed")
    if r["ready"] is not False:
        print("ready")
    grants(r)
    for step in ("dummy_load", "ptt_line", "on_air"):
        if r["interlock"][step]["ok"] is not False:
            print("step", step)
    if r.get("emcon") is False:
        print("emcon off")
if rx == "1":
    grants(ask("/run/gale-rx/control.sock"))
rows = []
if os.path.exists(table):
    with open(table, encoding="utf-8") as f:
        rows = [row for row in json.load(f)["radios"] if row.get("transmit")]
for row in rows:
    print("transmitter", row.get("radio"), row.get("ptt"))
for pid in filter(str.isdigit, os.listdir("/proc")):
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            argv = f.read(4096).split(b"\0")
    except OSError:
        continue
    if any(os.path.basename(a) == b"draws-send" for a in argv[:3]):
        print("keyed")
if any(row.get("ptt") == "draws-send" for row in rows):
    sys.path.insert(0, scripts)
    import station_values
    code, out, _err = station_values.ssh_unit(station_values.upstream_env(), station_values.gate_script())
    if code == 0:
        import radio_head
        if radio_head.parse_gate(out).kind != "absent":
            print("pi tx-enabled")
    elif code not in (None, 255):
        sys.exit("the Pi answers and its tx-enabled file cannot be read")
PY
)

# Not 0: a part cannot be read.
tx_state() {
    local found m sum u key=0 rx=0
    if [[ -e $KEY_STATE ]]; then
        found=$(sudo ls -A "$KEY_STATE") || return 1
        for m in "${MARKERS[@]}"; do
            grep -qxF "$m" <<<"$found" || continue
            sum=$(sudo sha256sum "$KEY_STATE/$m") || return 1
            echo "marker $m ${sum%% *}"
        done
    fi
    for u in gale-key gale-key-approver gale-rx gale-appa-tx; do
        ! systemctl is-active -q "$u" || echo "active $u"
        ! systemctl is-enabled -q "$u" 2>/dev/null || echo "enabled $u"
    done
    ! systemctl is-active -q gale-key || key=1
    ! systemctl is-active -q gale-rx || rx=1
    python3 -IB -c "$TX_PY" "$TABLES/radios.json" "$key" "$rx" "$STATION_SRC/scripts" 2>/dev/null
}

# Set up to transmit before this run: a marker, a step, a grant, or the Pi's tx-enabled file. A state that cannot be
# read counts as not set up, and stage 10 is then the strict check.
TX_START='' TX_PREPARED=0

# A run that does not complete can make a step lapse: a new core names no PTT port until stage 8 has entered it. The
# next run would then see that step as new. So such a run saves the steps that counted at its start and not at its end,
# each with the hash of its confirmation file. A later start takes a saved step into its state only while that same file
# is there. Nothing else is saved: a unit, a grant or the Pi's file that is new stops a run as before.
TX_CARRY=$STATE/tx.carry
declare -A STEP_MARKER=([dummy_load]=DUMMY_LOAD_CONFIRMED [ptt_line]=PTT_CONFIRMED [on_air]=ON_AIR_ENABLED)
CARRIED=() CARRIED_AT=''
step_marker() {  # step_marker STEP STATE: the marker line of STEP in STATE; fails when there is none
    grep -E "^marker ${STEP_MARKER[$1]} [0-9a-f]{64}$" <<<"$2"
}
# Takes the saved steps into TX_START. A file that is not there, not this user's own mode 600 file, or not complete in
# its form gives nothing.
carry_read() {
    local lines line step sum i
    CARRIED=() CARRIED_AT=''
    [[ -f $TX_CARRY && ! -L $TX_CARRY && -O $TX_CARRY && $(stat -c %a "$TX_CARRY") == 600 ]] || return 0
    mapfile -t lines <"$TX_CARRY"
    [[ ${lines[0]-} == "carry 1" && ${lines[1]-} =~ ^time\ [0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$ ]] ||
        return 0
    for line in "${lines[@]:2}"; do
        [[ $line =~ ^step\ (dummy_load|ptt_line|on_air)\ [0-9a-f]{64}$ ]] || return 0
    done
    CARRIED_AT=${lines[1]#time }
    for line in "${lines[@]:2}"; do
        read -r i step sum <<<"$line"
        [[ $(step_marker "$step" "$TX_START") == "marker ${STEP_MARKER[$step]} $sum" ]] &&
            ! grep -qxF "step $step" <<<"$TX_START" || continue
        TX_START+=$'\n'"step $step"
        CARRIED+=("$step")
    done
}
carry_write() {  # carry_write RC: at the end of a run
    local now step marker body=''
    ((!DRY)) || return 0
    # Only a run of all stages that ended well ends the wait.
    if (($1 == 0 && TO == 10)) && [[ -z $ONLY ]]; then rm -f "$TX_CARRY"; return 0; fi
    # Without gale-key's own answer nothing is known about a step: what was saved stays.
    [[ -n $TX_START ]] && now=$(tx_state) && grep -qx 'active gale-key' <<<"$now" || return 0
    for step in dummy_load ptt_line on_air; do
        grep -qxF "step $step" <<<"$TX_START" && ! grep -qxF "step $step" <<<"$now" || continue
        marker=$(step_marker "$step" "$TX_START") && [[ $(step_marker "$step" "$now") == "$marker" ]] || continue
        body+=$'\n'"step $step ${marker##* }"
    done
    if [[ -z $body ]]; then rm -f "$TX_CARRY"; return 0; fi
    rm -f "$TX_CARRY.new"
    (umask 077; printf '%s\n' "carry 1" "time ${CARRIED_AT:-$(date -u +%Y-%m-%dT%H:%M:%SZ)}${body}" >"$TX_CARRY.new") &&
        mv "$TX_CARRY.new" "$TX_CARRY" || say "  Cannot write $TX_CARRY."
}

take_tx_start() {
    TX_START=$(tx_state) || { TX_START=''; return 0; }
    carry_read
    ! grep -qE '^(marker |step |grant |ready$|pi )' <<<"$TX_START" || TX_PREPARED=1
    # A test's change in the middle of a run.
    [[ ${MARSCOM_DISPOSABLE-} != 1 || -z ${MARSCOM_TEST_AFTER_START-} ]] || bash -c "$MARSCOM_TEST_AFTER_START"
}
# For a station that was set up: nothing is keyed, and nothing is new or looser than at the start.
tx_unchanged() {
    local now new steps step
    now=$(tx_state) || { say "  The transmit state cannot be read now." >&2; return 1; }
    ! grep -qx keyed <<<"$now" || { say "  Something is keyed, or an order to key runs." >&2; return 1; }
    new=$(comm -13 <(sort <<<"$TX_START") <(sort <<<"$now") | sed -E '/^$/d;s/^(marker [A-Z_]+) .*/\1 (new or changed)/')
    [[ -z $new ]] || { say "  New or looser than at the start of this run: ${new//$'\n'/; }" >&2; return 1; }
    steps=$(sed -nE -e 's/^marker ([A-Z_]+) .*/\1/p' -e "s/^pi tx-enabled$/the Pi's tx-enabled file/p" \
        -e 's/^step (.*)/\1 step/p' -e 's/^grant (.*)/standing grant \1/p' <<<"$TX_START" | paste -sd ';' | sed 's/;/, /g')
    for step in "${CARRIED[@]}"; do
        ! grep -qxF "step $step" <<<"$now" ||
            say "  The step $step counted before the unfinished run of $CARRIED_AT, which made it lapse: it is not new."
    done
    say "  This station was set up to transmit before this run (steps confirmed: ${steps:-gale-key is ready})."
    say "  This run did not change that."
}

# ---- Stage 10: lock check (reads only) ----

running_units() { awk '$3 == "active" || $3 == "activating" || $3 == "reloading" {print $1}'; }
# A process and every process it started.
family() {
    local c
    echo "$1"
    for c in $(cat /proc/"$1"/task/*/children 2>/dev/null); do family "$c"; done
}
# No serial port and no sound device is open in the controller or a process of it.
holds_no_device() {
    local main pid links try
    main=$(systemctl show gale-rx -p MainPID --value)
    [[ $main =~ ^[1-9][0-9]*$ ]] || return 1
    for pid in $(family "$main"); do
        # A descriptor that closes while find lists it gives an error: list again, three times in all,
        # and decide on a complete listing only. Any other error fails at once.
        for try in 1 2 3; do
            [[ -d /proc/$pid ]] || continue 2
            links=$(sudo env LC_ALL=C find "/proc/$pid/fd" -type l -printf '%l\n' 2>&1) && break
            [[ -d /proc/$pid ]] || continue 2
            ((try < 3)) && grep -q '^find: ' <<<"$links" &&
                ! grep -E '^(find|sudo|env): ' <<<"$links" |
                    grep -qvE "^find: '/proc/$pid/fd/[0-9]+': No such file or directory$" || return 1
        done
        ! grep -qE '^/dev/(tty|serial|snd|scu17|rfcomm)' <<<"$links" || return 1
    done
}
# What the running gale-rx.service really is: this user's, set to radio = none, saying so itself,
# and holding no device.
no_radio_controller() {
    [[ $(systemctl show gale-rx -p User --value) == "$(id -un)" ]] && no_radio_conf && controller_answers && holds_no_device
}

# A transmitter on a Raspberry Pi keys without gale-key: its own rule, read only, whatever runs here
# (station_values.py locked). No grant, no draws-send, and the Pi's tx-enabled file absent where it answers.
head_table() { [[ -e $TABLES/radios.json ]] && values head-table; }
locked_head() {
    ! systemctl is-active -q gale-rx || [[ $(systemctl show gale-rx -p User --value) == "$(id -un)" ]] || return 1
    values locked
}

# A station with a radio: gale-key, its approver and the controller may run. Nothing may be able to
# key: gale-key's own status must say locked (no step, no grant), and the markers are checked below.
locked_radio() {
    local unit
    [[ -e $TABLES/radios.json ]] || return 1  # no radio table: only the no-radio controller may run
    for unit in gale-rx gale-key gale-key-approver; do
        ! systemctl is-active -q "$unit" || [[ $unit == gale-key-approver ]] ||
            [[ $(systemctl show "$unit" -p User --value) == "$(id -un)" ]] || return 1
    done
    values locked
}

# The controller's own transient user units (docs/rx-scheduler.md, sections 4 and 7a): the recordings
# mover, which moves files, and the decoder, which reads recordings. Neither can key. Each line: the
# unit's name, then the gale_rx.py command it runs.
CONTROLLER_UNITS=('gale-rx-mover.service flush-buffer( --keep [^ ;]+)*'
                  'gale-rx-decode.service decode( --no-ale)?( --recover)? [^ ;]+')
# The whole command of such a unit, as systemd shows it: gale_rx_command EXECSTART ARGUMENTS.
gale_rx_command() {
    local re='^\{ path=[^ ;]*/python3[0-9.]* ; argv\[\]=[^ ;]*/python3[0-9.]* -I [^ ;]*/gale_rx\.py --private [^ ;]+ '"$2"' ; ignore_errors=[^}]*\}$'
    [[ $1 =~ $re ]]
}
# True when the user unit UNIT runs that command, or has ended since it was listed.
runs_only() {  # runs_only UNIT ARGUMENTS
    local cmd state
    cmd=$(systemctl --user show "$1" -p ExecStart --value 2>/dev/null)
    ! gale_rx_command "$cmd" "$2" || return 0
    state=$(systemctl --user show "$1" -p ActiveState --value 2>/dev/null)
    [[ $state == inactive || $state == failed || $state == deactivating ]]
}

check_10() {
    local active found m r bad=0 units user_units
    units=$(systemctl list-units --all --plain --no-legend "${KEYING_UNITS[@]}" 2>/dev/null | running_units)
    if ((TX_PREPARED)); then  # the station's own keying units; what they may do is compared below
        for r in gale-rx gale-key; do
            [[ $(systemctl show "$r" -p User --value) != "$(id -un)" ]] || units=$(grep -vx "$r.service" <<<"$units")
        done
        units=$(grep -vx gale-key-approver.service <<<"$units")
    else
        if grep -qx gale-rx.service <<<"$units" && no_radio_controller; then
            say "  gale-rx.service: the controller with no radio. It holds no serial port and no sound device."
            units=$(grep -vx gale-rx.service <<<"$units")
        fi
        if head_table; then
            if locked_head; then units=$(grep -vx gale-rx.service <<<"$units"); else bad=1; fi
        fi
        if grep -qxE 'gale-(rx|key|key-approver)\.service' <<<"$units" && locked_radio; then
            units=$(grep -vxE 'gale-(rx|key|key-approver)\.service' <<<"$units")
        fi
    fi
    for r in $units; do  # the RTP sender and the live decoders of scripts/install_modems.sh
        ! receive_only_unit "$r" || units=$(grep -vxF "$r" <<<"$units")
    done
    # The Appendix A transmitter: exactly this script's unit, on a station that was set up or that is locked.
    if grep -qx gale-appa-tx.service <<<"$units" && appa_unit_ours &&
        { ((TX_PREPARED)) || { [[ -e $TABLES/radios.json ]] && values locked; }; }; then
        units=$(grep -vx gale-appa-tx.service <<<"$units")
    fi
    user_units=$(systemctl --user list-units --all --plain --no-legend "${KEYING_UNITS[@]}" 2>/dev/null | running_units)
    local entry unit
    for entry in "${CONTROLLER_UNITS[@]}"; do
        unit=${entry%% *}
        if grep -qxF "$unit" <<<"$user_units" && { [[ -e $TABLES/radios.json ]] || no_radio_controller; } &&
            runs_only "$unit" "${entry#* }"; then
            say "  $unit (user): the controller's own work on recordings. It cannot key."
            user_units=$(grep -vxF "$unit" <<<"$user_units")
        fi
    done
    active=$(printf '%s\n' "$units" "$user_units" | sed '/^$/d')
    if [[ -n $active ]]; then
        say "  A keying unit is active: ${active//$'\n'/ }" >&2
        bad=1
    fi
    if ((TX_PREPARED)); then
        tx_unchanged || bad=1
    elif [[ -e $KEY_STATE ]]; then
        found=$(sudo ls -A "$KEY_STATE") || { say "  Cannot read $KEY_STATE." >&2; return 1; }
        for m in "${MARKERS[@]}"; do
            grep -qxF "$m" <<<"$found" && { say "  A transmit step marker is there: $KEY_STATE/$m" >&2; bad=1; }
        done
    fi
    return "$bad"
}

# ---- Run ----

stage() {
    local n=$1
    CURRENT=$n
    say "Stage $n: ${NAMES[n]}"
    # Here, not in work_8: a station with a radio passes check_8 and does not run it.
    if ((n == 8 && !DRY)); then name_modules; fi
    if ((n == 0)); then
        check_0
        RESULT[0]="done"
    elif ((n == 7)) && [[ -z $SCREEN ]]; then
        RESULT[7]="not chosen"
        [[ ! -e $NO_MONITOR ]] || RESULT[7]="no monitor, as you answered (to change it: --screen monitor)"
    elif "check_$n"; then
        RESULT[n]="already there"
    elif ((DRY)); then
        "work_$n"
        RESULT[n]="would do"
    else
        CHANGED=1
        "work_$n"
        "check_$n" || die "Stage $n (${NAMES[n]}) did not pass its check."
        RESULT[n]="done"
    fi
    if ((n == 3)); then  # the sources are there now, at this run's pins
        load_parts
        receiver_possible
    fi
    ((!FRESH || n != 8)) || fresh_tree
    # work_8 restarts the core for a new table. Where it did not run, it is done here.
    if ((n == 8 && !DRY)) && [[ -e $STATE/restart-needed && -x $BIN/appliance-core ]]; then
        restart_both
        rm -f "$STATE/restart-needed"
    fi
    local had=0
    [[ ! -e $STATE/radio-side.done ]] || had=1
    if ((n == 8)) && [[ -n $VALUES ]]; then apply_values; fi
    if ((n == 8 && !DRY)); then radio_refresh; fi
    if ((n == 8)) && [[ ${RESULT[8]} != "would do" ]]; then
        if [[ -e $STATE/radio-side.done ]]; then
            RESULT[8]="controller with the radio$( ((had)) && echo ' (already there)')"
        elif radio_configured; then
            RESULT[8]="a radio is configured: not changed"
        elif [[ ${RESULT[8]} == "already there" ]]; then
            RESULT[8]="controller runs, no radio connected (already there)"
        else
            RESULT[8]="controller runs, no radio connected"
        fi
    fi
    if ((n == 9 && !DRY)); then idle_report; fi
    if ((n == 9)) && [[ ${RESULT[9]} != "would do" ]]; then
        RESULT[9]="records folder, health and time${GPS_STATE:+; $GPS_STATE} (${RESULT[9]})"
    fi
    CURRENT='' LAST=$n
}

# ---- A run that did not complete ----

# Ctrl-C, TERM and HUP. With no trap, finish() can get status 0, and the script goes on after a program that handles
# the signal itself. In a run a second signal is ignored: the lock check and the report run to their end.
stopped() {  # stopped NAME STATUS
    trap '' INT TERM HUP PIPE
    exec >&3 2>&4  # the signal can come while the output of a command goes to another place
    progress_stop
    STOPPED=$1
    if ((RUNNING)); then say "Stopped by $1. Wait: the lock check runs."
    else say "Stopped by $1. The run did not complete. Start the same command again."; fi
    exit "$2"
}
end_report() {  # end_report STAGE OLD: the stage that was cut, or empty; 1 when this run left the old installation
    local where="before stage 0" cmd
    [[ -z $LAST ]] || where="after stage $LAST (${NAMES[LAST]})"
    [[ -z $1 ]] || where="in stage $1 (${NAMES[$1]})"
    if [[ -n $STOPPED ]]; then say "STOPPED $where by $STOPPED. The run did not complete."
    else say "FAILED $where. The run did not complete."; fi
    if (($2)); then say "The old installation was not changed. Its services were not stopped."
    elif ((!DRY)); then
        [[ -z $1 && -z $STOPPED ]] || say "The station is not complete."
        ! systemctl --user is-active -q appliance-core || say "The message core runs."
    fi
    if ((VERSION_REFUSED)); then say "Type the lines of your choice above. The same command alone is refused again."; return 0; fi
    [[ -n $STOPPED ]] || say "Correct the fault that is named above."
    if [[ -n ${MARSCOM_GUIDED_RUN-} ]]; then cmd=$MARSCOM_GUIDED_RUN
    elif ((REVIEW)); then say "Then start the setup again, in the same way as before."; return 0
    else cmd=$(printf '%q ' "$0" "${ARGS[@]}"); fi
    [[ -z $INDEX_GIVEN ]] || cmd="MARSCOM_INDEX_REF=$(printf '%q' "$INDEX_GIVEN") $cmd"
    say "Start the same command again to continue:"
    say_command "  ${cmd% }"
}

finish() {
    local rc=$? n call="not set" cut=$CURRENT old=0
    trap - EXIT
    trap '' INT TERM HUP PIPE
    ((rc || !RUNNING)) || rc=1  # status 0 before the end of the run is not a success
    [[ -z $CURRENT ]] || RESULT[CURRENT]=failed
    if [[ -n $STOPPED ]]; then
        [[ -z $cut ]] || RESULT[cut]=stopped
        # Stage 0 only reads, so the state now is that of the start.
        [[ -n $LAST ]] || take_tx_start
    fi
    # A fresh run before its removal, with no earlier one that did not end well; or the download of an update of a
    # complete installation.
    ((!FRESH)) || [[ -e $FRESH_UNITS ]] || old=1
    ((!FETCHING)) || [[ ! -e $STATE/installed.record ]] || old=1
    if ((FRESH)); then fresh_finish "$rc"; rc=$?; fi
    ((FRESH || DRY || rc)) || rm -rf "$BASE/download"  # what an update downloaded
    if [[ -z ${RESULT[10]-} ]]; then  # the lock check runs also when a stage stopped the run
        say "Stage 10: ${NAMES[10]}"
        if ! check_10; then RESULT[10]=failed
        elif ((TX_PREPARED)); then RESULT[10]="done: transmit as before this run"
        else RESULT[10]="done"; fi
    fi
    if [[ ${RESULT[10]} == failed ]]; then
        say "STOP: TRANSMIT IS NOT LOCKED. Look at this computer before a radio is connected." >&2
        rc=1
    fi
    carry_write "$rc"
    say ""
    say "$( ((DRY)) && echo 'Dry run: nothing was changed.' || echo 'Result:')"
    # On a terminal a good result stays short enough for one screen: the log has the list.
    if ((!DRY && !rc)) && [[ -t 1 && -n $LOG ]]; then
        for n in {0..10}; do printf '  %2d  %-22s %s\n' "$n" "${NAMES[n]}" "${RESULT[n]:-not run}"; done >>"$LOG"
        say "  Each stage of this run passed. The log has the list."
    else
        for n in {0..10}; do say "$(printf '  %2d  %-22s %s' "$n" "${NAMES[n]}" "${RESULT[n]:-not run}")"; done
    fi
    if ((rc)); then  # nothing of the advice for a finished station
        end_report "$cut" "$old"
        [[ -z $LOG ]] || say "The log is $LOG"
        exit "$rc"
    fi
    "$BIN/appliance-cli" api setup_status 2>/dev/null | grep -q '"setup_needed": *false' && call="already there"
    say "$(printf '      %-22s %s' "Station call" "$call")"
    local side="manual"
    [[ ! -e $STATE/radio-side.done ]] || side="radio installed; set up the receiver by hand"
    say "$(printf '      %-22s %s' "Radio and receiver" "$side")"
    local own chans=manual
    ((!APPLIED)) || chans="plan from the station values and the service channel tables; check your licence"
    for n in $(all_services); do
        own="not set (sends are refused without it)"
        ! grep -qs '^[[:space:]]*[^#[:space:]]' "$HOME/greybeard-ale/local/$n/own_address.txt" || own="already set"
        ((!APPLIED)) || [[ ! -f $VALUES/identity/$n/own_address.txt ]] || own="from the station values"
        say "$(printf '      %-22s %s' "$(service_label "$n") own address" "$own")"
    done
    say "$(printf '      %-22s %s' "Channels and licence" "$chans")"
    ((DRY)) || [[ ! -d $TABLES/services || ! -f $VALUES_PY ]] || ! command -v python3 >/dev/null || values peer-notes
    if [[ $call == "not set" ]]; then
        say "This station has no call yet. Start the guided setup. It asks for each value of your station:"
        say "python3 $STATION_SRC/scripts/guided_setup.py"
        say "Or give only the call in a browser on this computer: $URL"
    fi
    ((DRY || !APPLIED)) || not_in_use || true
    if [[ $SCREEN == monitor && ${RESULT[7]-} =~ ^(done|already) ]]; then
        say "The monitor shows the station screen. Ctrl+Alt+F2 gives a login."
        say "Every chromium on this computer now opens the station screen only."
        [[ $(systemctl get-default 2>/dev/null) != graphical.target ]] ||
            say "The desktop still starts with the computer and can take the monitor."
    fi
    say "Each start of the station is in EMCON (radio silence), also after this installation: it sends nothing."
    say "To release it: press F11 on the station screen. Read how many messages wait and which automatic modes are on."
    say "Then press y. This script never releases it."
    if [[ -e $STATE/radio-head ]] && ((!DRY)); then
        say "The transmitter is on a Pi. Transmit needs the Pi's tx-enabled file; this script does not make it."
        station_py "$RADIO_PY" pi - "$STATE" "$TREE"
    fi
    if ((!TX_PREPARED)) && [[ -e $STATE/radio-side.done && ! -e $STATE/radio-head ]] &&
        ! systemctl is-enabled -q gale-key 2>/dev/null; then
        say "This station does not transmit yet: gale-key is installed and not enabled. Until then the radio stays on the"
        say "frequency set by hand: the controller defers every tune."
        say "A start of gale-key can raise the PTT line for a moment: switch the radio off or connect it to a dummy"
        say "load. Then restart the computer, start the guided setup and select 'Make the station ready to transmit'."
        say "It starts gale-key now and at each start of the computer (docs/guided-setup.md). From then, at each start"
        say "of the computer the radio can transmit for a moment, also when no person is there:"
        say "python3 $STATION_SRC/scripts/guided_setup.py${VALUES:+ --dir $VALUES}"
    fi
    if [[ -e /etc/systemd/system/gale-appa-tx.service ]] && ! systemctl is-enabled -q gale-appa-tx 2>/dev/null; then
        say "gale-appa-tx (the 5066 node's transmitter) is installed and not enabled. A new member uses the guided setup:"
        say "'Make the station ready to transmit' starts it now and at each start of the computer"
        say "(docs/guided-setup.md)."
    fi
    local m
    for m in "${NOTES[@]}"; do say "      by hand: $m"; done
    # A run that did no work keeps the record, so that --verify still shows what changed since.
    if ((!DRY && !rc)) && [[ -e $STATE/owns-core ]] && { ((CHANGED)) || [[ ! -e $STATE/installed.record ]]; }; then
        save_record
    fi
    [[ -z $LOG ]] || say "The log is $LOG"
    exit "$rc"
}

exec 3>&1 4>&2  # for stopped() and the progress lines
[[ ! -t 3 ]] || PROGRESS=1
trap 'stopped Ctrl-C 130' INT
trap 'stopped TERM 143' TERM
trap 'stopped HUP 129' HUP
if ((FRESH)); then
    [[ -f $STATION_SRC/scripts/install_fresh.sh ]] ||
        { echo "REFUSED: --fresh needs the whole mARScom-station checkout. Nothing was changed." >&2; exit 2; }
    # shellcheck source=scripts/install_fresh.sh
    . "$STATION_SRC/scripts/install_fresh.sh"
    fresh_preflight  # a refusal and a dry run end here
fi
if ((VERIFY)); then verify; exit; fi
if ((!DRY)); then
    mkdir -p "$STATE" || { echo "Cannot make $STATE" >&2; exit 1; }
    LOG=$STATE/run-$(date -u +%Y%m%dT%H%M%SZ)-$$.log
    : >"$LOG"
fi
if ((UNDO)); then
    ((EUID != 0)) || die "Do not run this script as root. Run it as the station user."
    undo_quiet
    record "$KEEP_MARK" "--undo-quiet"
    say "Later runs keep the desktop. To turn it off again: scripts/install.sh --quiet"
    exit 0
fi
((FRESH)) || version_gate  # before the first change
trap finish EXIT
RUNNING=1
stage 0
if ((AGAIN)); then
    if ((DRY)); then would "remove $KEEP_MARK"; else rm -f "$KEEP_MARK"; fi
elif ((KEEP)); then
    record "$KEEP_MARK" "--keep-desktop"
elif [[ -e $KEEP_MARK ]]; then
    KEEP=1
fi
# A dry run with --quiet reads no marker, so it shows what --quiet would turn off.
((!KEEP)) || say "The desktop is kept. To turn it off: scripts/install.sh --quiet"
if ((${ONLY:-0} == 7)) || { [[ -z $ONLY ]] && ((TO >= 7)); }; then screen_plan; fi
((!FRESH)) || fresh_fetch  # every download, before the first stop or removal
((!FRESH)) || fresh_begin
for n in {1..9}; do
    if [[ -n $ONLY ]]; then ((n == ONLY)) || continue; else ((n <= TO)) || continue; fi
    ((n != 3)) || update_fetch
    stage "$n"
    if ((n == 3 && VERSION_LATE)); then
        VERSION_SKIP=$(other_files "$SRC/mARScom/station-files.txt")
        version_check "$(listed_station "$SRC/mARScom/station-pins.txt")" "The programs were not built."
    fi
    # The controller is needed again for the stages after the radio.
    ((!FRESH || n != 8)) || fresh_resume system gale-rx.service
done
((!FRESH)) || fresh_end
RUNNING=0  # each stage that was asked for ran to its end
