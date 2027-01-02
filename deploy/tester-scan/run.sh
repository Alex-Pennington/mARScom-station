#!/bin/bash
# SPDX-License-Identifier: GPL-3.0-or-later
# Keeps ale-scan scanning HFN on this station's receiver and logging, for marscom (Tyr, Alex 2026-12-05).
# Started by cron @reboot and by tools/tester_scan.py; one copy only. Restarts the scanner 30 s after it stops.
# The receiver is receiver.conf's, written by tools/tester_scan.py install from the station's profile and read
# before each start (no line of it is run as shell):
#   source rtlsdr      ./ale-scan --source rtlsdr --plan PLAN (also when receiver.conf is absent: hfn-rtlsdr)
#   source cat-audio   ./ale-scan --source cat-audio --plan PLAN --data-file DATA_FILE --cat-port CAT_PORT
#                      --audio-device AUDIO_DEVICE --cat-helper ./radio_cat.py: a receive-only, set-only radio
#                      (issue #172, route (b)); ale-scan starts radio_cat.py, which sends the radio only its
#                      family's allow-listed commands, and arecord, and ends both when it exits.
# Marking (the station's logs say CUI, Alex 2026-12-08): receiver.conf's "marking CUI" line, read once at this
# script's start, puts "CUI" on its own as the first line of every log it writes. It is the first line sent to
# rotate_log.py, which keeps it at the top of ale-scan.log and ale-scan.log.1 (rotate_log.py says how), and the first
# line of view.log. Without that line nothing is marked. tools/tester_scan.py writes it when the plan carries a
# station's extra scan groups (a .qrg's channels, which are CUI).
# Each start logs "run.sh: receiver NAME" before "run.sh: ale-scan starting". A receiver.conf it cannot use is
# logged and tried again in 30 s; nothing is started on it.
# The log writer keeps the active log and one previous log, rotating while the scanner is running.
# Under the same lock it serves the owner's page, view.py, to his home LAN on port 8731, restarted 10 s after it stops.
#
# It runs as its own process group, and every process it starts holds run.lock open. A TERM or INT ends the
# whole group (scanner, page and their sleeps), then waits until the scanner, its arecord and its CAT helper have
# exited, at most STOP_WAIT_S, so a start that follows finds the sound card and the CAT port free (issue #177); one
# still running then is killed, and named in the log. Then it logs "run.sh: stopped". tools/tester_scan.py stop
# sends TERM to every process that holds run.lock, again every 0.5 s: the wait ignores those.
# Deployed by tools/tester_scan.py from deploy/tester-scan/run.sh.

# Its own process group: a stop ends everything it started, and nothing else.
if [ "$(ps -o pgid= -p "$$" | tr -d ' ')" != "$$" ]; then
    exec setsid "$0" "$@"
fi

cd "$HOME/ale-scan" || exit 1
exec 9>run.lock
flock -n 9 || exit 0
test -r rotate_log.py || exit 1

stamp() { date -u +%FT%TZ; }

# receiver.conf's marking line: CUI, or empty when it has none (or there is no receiver.conf).
marking=""
if [ -r receiver.conf ]; then
    while IFS=' ' read -r key val; do
        if [ "$key" = marking ] && [ "$val" = CUI ]; then marking=CUI; fi
    done < receiver.conf
fi

# The page: one copy, on 0.0.0.0:8731 for loopback and the private LAN only (view.py refuses other clients).
# Its log holds its last run only, under the banner when marking is on.
(
    while true; do
        {
            if [ -n "$marking" ]; then printf '%s\n' "$marking"; fi
            python3 -I view.py
        } > view.log 2>&1
        sleep 10
    done
) &

# Keep the log writer alive through TERM so it can drain the final stop line.
exec 8> >(trap '' TERM INT; exec python3 -I rotate_log.py)
# The banner first, at each start: rotate_log.py marks its logs by it.
if [ -n "$marking" ]; then printf '%s\n' "$marking" >&8; fi

# ale-scan closes its CAT helper and its arecord within 3 s each, killing either one that is still running then; 8 s
# covers both, and stays under tools/tester_scan.py stop's 12 s of TERM before it sends KILL.
STOP_WAIT_S=8

# The scanner's processes left in this run's process group, into left: ale-scan, arecord and the CAT helper
# (a command line naming radio_cat.py). Read from /proc, with no subshell. 1 when none is left.
scanner_left() {
    local f st comm rest arg
    local -a fl av
    left=()
    for f in /proc/[0-9]*; do
        { read -r st < "$f/stat"; } 2>/dev/null || continue
        comm=${st#*\(}
        comm=${comm%\)*}
        rest=${st##*\) }
        read -r -a fl <<< "$rest"
        [ "${fl[2]}" = "$$" ] || continue
        if [ "$comm" = ale-scan ] || [ "$comm" = arecord ]; then
            left+=("${f#/proc/}")
            continue
        fi
        { mapfile -d '' -t av < "$f/cmdline"; } 2>/dev/null || continue
        for arg in "${av[@]}"; do
            if [[ $arg == *radio_cat.py ]]; then
                left+=("${f#/proc/}")
                break
            fi
        done
    done
    [ "${#left[@]}" -gt 0 ]
}

# Microseconds since the epoch, with no subshell.
now_us() { local t=${EPOCHREALTIME//[.,]/}; printf -v "$1" '%s' "$t"; }

# Waits until scanner_left finds none, or for $1 s by the clock (a scan of /proc can be slow on a busy host).
wait_scanner() {
    local now end
    now_us now
    end=$((now + $1 * 1000000))
    while scanner_left; do
        now_us now
        [ "$now" -lt "$end" ] || return 1
        sleep 0.1
    done
    return 0
}

on_stop() {
    trap '' TERM INT  # a TERM sent again while this waits does not cut the wait short
    kill -TERM -- "-$$" 2>/dev/null
    if ! wait_scanner "$STOP_WAIT_S"; then
        printf '%s run.sh: stop: %s of the scanner'"'"'s processes still running after %s s; killed\n' "$(stamp)" \
            "${#left[@]}" "$STOP_WAIT_S" >&8
        kill -KILL "${left[@]}" 2>/dev/null
        wait_scanner 2
    fi
    printf '%s run.sh: stopped\n' "$(stamp)" >&8
    exit 0
}
trap on_stop TERM INT

# receiver.conf into args (ale-scan's arguments) and name; 1 with why set when it cannot be used.
read_conf() {
    local key val src="" plan="" data="" port="" dev=""
    name="" why=""
    if [ ! -e receiver.conf ]; then
        name="RTL-SDR"
        args=(--source rtlsdr --plan hfn-rtlsdr)
        return 0
    fi
    while IFS=' ' read -r key val; do
        case "$key" in
            source) src=$val ;;
            name) name=$val ;;
            plan) plan=$val ;;
            data_file) data=$val ;;
            cat_port) port=$val ;;
            audio_device) dev=$val ;;
        esac
    done < receiver.conf
    if [[ ! $plan =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]] || [ ! -r "$plan" ]; then
        why="no plan beside run.sh"; return 1
    fi
    case "$src" in
        rtlsdr)
            args=(--source rtlsdr --plan "$plan") ;;
        cat-audio)
            if [[ ! $data =~ ^[a-z0-9][a-z0-9_-]*\.json$ ]] || [ ! -r "$data" ]; then
                why="no radio data file beside run.sh"; return 1
            fi
            if [ ! -r radio_cat.py ]; then why="no radio_cat.py beside run.sh"; return 1; fi
            if [[ ! $port =~ ^/dev/ ]]; then why="no cat_port"; return 1; fi
            if [ -z "$dev" ]; then why="no audio_device"; return 1; fi
            args=(--source cat-audio --plan "$plan" --data-file "$data" --cat-port "$port" --audio-device "$dev"
                  --cat-helper ./radio_cat.py) ;;
        *)
            why="source is neither rtlsdr nor cat-audio"; return 1 ;;
    esac
    [ -n "$name" ] || name=$src
    return 0
}

# Children run in the background and are waited for, so a TERM is handled at once, not when ale-scan exits.
while true; do
    if ! read_conf; then
        printf '%s run.sh: receiver.conf: %s; ale-scan not started, trying again in 30 s\n' "$(stamp)" "$why" >&8
        sleep 30 &
        wait "$!"
        continue
    fi
    printf '%s run.sh: receiver %s\n' "$(stamp)" "$name" >&8
    printf '%s run.sh: ale-scan starting\n' "$(stamp)" >&8
    ./ale-scan "${args[@]}" >&8 2>&1 &
    wait "$!"
    rc=$?
    printf '%s run.sh: ale-scan exited %s; restarting in 30 s\n' "$(stamp)" "$rc" >&8
    sleep 30 &
    wait "$!"
done
