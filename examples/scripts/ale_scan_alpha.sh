#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
#
# On-air ALE scanning on Alpha: RSP2 here, decoding here first, compute for overflow
# (docs/decode-routing.md).
#
#   scripts/ale_scan_alpha.sh [extra ale-scan options]
#
# Run on Alpha from ~/greybeard-ale (scripts/deploy_alpha.sh puts it there).
# Run it as user unit ale-scan, which scripts/install_scan_unit.sh installs together
# with the engine link unit ale-engine-link.
#
# What it does:
#   - clears sdrplay.service's failed state (it dumps core on SIGTERM) and starts it;
#     never enables it, and stops it again on every exit path
#   - decodes on the station's own ale-engine at 127.0.0.1:$GALE_ENGINE_PORT (default 7373,
#     the port scripts/ale_engine_station.sh listens on; 1 to 65535, anything else is
#     refused) (user unit ale-engine, scripts/ale_engine_station.sh), and hands new visits to compute's ale-engine
#     (GALE_OVERFLOW, default 127.0.0.1:7374, which user unit ale-engine-link.service
#     forwards to compute through Host ale-overflow, the restricted LAN ssh key) while the
#     station's engine cannot keep up: ale-scan --route-* (docs/decode-routing.md).
#     GALE_OVERFLOW= (set and empty) runs with no overflow engine. Visits no engine can
#     take now are spooled to $GALE_SPOOL (default local/spool) and drained later;
#     compute's captures and verdicts come back to $GALE_CAPTURES (default local/captures),
#     where the station's engine writes its own. ale-scan reconnects on its own and
#     decodes here while no engine answers. GALE_OWN_LINK=1 opens a one-shot forward to
#     compute of the launcher's own instead of the unit's; nothing reopens that one.
#   - runs ale-scan with the engine, phoenix-wwv's pinned wwv_live for clock sync,
#     and -v; words to $GALE_WORDS/words-YYYYMMDD.jsonl (tools/daylog.py), its log to
#     $GALE_SCAN_LOG. Defaults: GALE_WORDS=local, GALE_SCAN_LOG=local/ale-scan.log,
#     relative to the repo. Both directories are created when missing.
#   - traces the RSP2 sample counter to $GALE_RSP2_TRACE (default local/rsp2_trace.log,
#     at most 2 x 32 MB; GALE_RSP2_TRACE= turns it off), its directory created
#   - gives ale-scan --wwv-dir $GALE_WWV_DIR (default local/wwv): the WWV clock fix
#     (clock.json, clock_history.jsonl), anchor.json, band_scan.log and wwv_live.log
#   - On Alpha the scanner unit points these four at the data store
#     (install_scan_unit.sh --words, --scan-log, --rsp2-trace, --wwv-dir). A setting
#     under $GALE_STORE (default /srv/greybeard-store) is used only when the store is a
#     mount point (mountpoint -q), not mounted read-only (findmnt), and a real write
#     probe (create, write with fsync, hard link, delete: the catch-up places files by link; GALE_STORE_PROBE_SECS, default 10, under
#     timeout and never waited on past that) succeeds in each of their directories.
#     Otherwise every store output falls back to its local/ default above, one
#     "STORE NOT MOUNTED" line names them and says why, and the scan goes on. A write
#     to an unmounted store would land on the root filesystem, hidden once it is mounted.
#   - While the store is in use it is checked the same way every GALE_STORE_WATCH_SECS
#     (default 30). When it fails, one "STORE FAILED" line goes to stderr and to
#     local/ale-scan.log, ale-scan gets TERM and ends its visit as on a stop, and the
#     launcher exits 75; the unit's Restart=on-failure starts it again. The failure is
#     kept in $XDG_RUNTIME_DIR/ale-scan.store-failed (time and reason; tmpfs, so a reboot
#     clears it): for 60 min after it a start uses local/ without probing the store, so a
#     flapping or slow store is not returned to; after that the store is probed again. A
#     run that has not ended GALE_STORE_GRACE_SECS (default 110) later is killed, after
#     the watch has stopped sdrplay.service itself. daylog.py gets --fallback
#     local/fallback/words/words, and --fsync for words on the store, so words whose store
#     file stops taking writes (or syncs) land in local/fallback/. The three *_SECS
#     settings take positive integers; any other value is replaced by its default.
#   - Words, captures and the spool set under the store fall back to local/fallback/
#     (words/, captures/, spool/), which holds nothing else. At a start where the store
#     passes its checks, tools/store_catchup.py first moves the fallback's words, spool and
#     captures (the results ale-scan wrote there) into the store (one "catch-up:" line; run
#     under deadline() with GALE_STORE_CATCHUP_SECS, default 600). A station engine still
#     writing its captures to local/fallback/ is restarted instead, and its own start moves
#     them (scripts/ale_engine_station.sh, under timeout). The core reads only the store.
#   - Recordings and captures (a held net slot, the control socket's record) are made
#     by the engine that decodes the visit; compute's come back to $GALE_CAPTURES.
#   - opens ale-scan's control socket (mode 0600; status, hold, release, record, plan)
#     at $XDG_RUNTIME_DIR/ale-scan.sock, or /run/user/$(id -u)/ale-scan.sock when
#     XDG_RUNTIME_DIR is unset. GALE_CONTROL=PATH puts it elsewhere; GALE_CONTROL=
#     (set and empty) turns it off. Plans named over it are read from the plan's directory.
#   - holds the RSP2 lock $XDG_RUNTIME_DIR/ale-scan.rsp2.lock (flock) for the whole run, and
#     ale-scan inherits it: a second launcher waits for it up to GALE_RSP2_LOCK_SECS
#     (default 150) and then refuses
#
# Services (docs/station-controller.md, "The scanner"; docs/services.md): the scanner is the
# RSP2's driver under the station controller, and what it scans comes from the service tables,
# read through the one loader (tools/services.py, $GREYBEARD_SERVICES_DIR, else
# /etc/greybeard-ale/services) by tools/scan_set.py. Receive only.
#   - The scan set is every channel of each worked service that is on (the operator's list,
#     which the controller keeps in local/scan/services-on), from its table's receive.scan_plan.
#     It is built into local/scan/ (0600: it may hold restricted frequencies), and the
#     controller orders the scanner onto a new one there (ale-scan --plan-dir local/scan).
#   - One service's scan_plan may be a net schedule (.txt): each slot is run until the next,
#     its net slots that service alone and held (no WWV block, holds up to an hour), its free
#     slots with the others merged in. The list is read again at each slot.
#   - Each worked service gets its own folders from its table's data columns: word_log,
#     captures, spool and fallback; <terminal> is $GALE_TERMINAL_DIR (default
#     $GALE_STORE/greybeard-ale/$(hostname -s)). Words carry their service (ale-scan) and the
#     day log writes each to its service's word_log; a word of no service here is dropped.
#   - The base service (scan_set.py base: the one with the net schedule, else the first whose
#     table allows the overflow engine) is the only one whose windows may go to the overflow
#     engine and the spool; every other service's windows are decoded here only.
#   - The scanner shows the identity of the first service whose table has an identity_file
#     and listen_only_without_call (ale-scan --own); no call in it is LISTEN ONLY.
#   - The radio-wide outputs (scan log, RSP2 trace, WWV) stay as above, under local/.
# scripts/lib_world.sh, local/world, GALE_WORLD, the GALE_AMATEUR_* settings, local/merged/,
# local/override.txt and the PLAN argument are retired (a PLAN given is refused, named). The
# launcher ignores SIGHUP.
set -uo pipefail

case ${1:-} in -* | "") ;; *) echo "[ale_scan_alpha] refusing: a PLAN argument is retired; the scan set comes from the service tables (docs/station-controller.md)" >&2; exit 2 ;; esac
cd "$(dirname "$0")/.." || exit 1
mkdir -p local
LOCAL=local
trap '' HUP   # a reload (SIGHUP) is ale-scan's (--own); this shell and its pipeline go on
WWV_LIVE=${WWV_LIVE:-$HOME/wwv-live/mbfcf6fa/build/wwv_live}
refuse() { echo "[ale_scan_alpha] refusing: $*" >&2; exit 2; }
PORT=${GALE_ENGINE_PORT:-7373}  # the station engine's port (Data link: where visits are decoded first)
case $PORT in '' | *[!0-9]* | 0*) refuse "GALE_ENGINE_PORT is a port, 1 to 65535: $PORT" ;; esac
[ "$PORT" -le 65535 ] || refuse "GALE_ENGINE_PORT is a port, 1 to 65535: $PORT"
STATION=$PWD
SCANDIR=$LOCAL/scan
mkdir -p "$SCANDIR" && chmod 700 "$SCANDIR"
STORE=${GALE_STORE:-/srv/greybeard-store}
while [[ $STORE == ?*/ ]]; do STORE=${STORE%/}; done     # /srv/greybeard-store/ matches too
TERMINAL_DIR=${GALE_TERMINAL_DIR:-$STORE/greybeard-ale/$(hostname -s)}
# Each worked service's folders, from its table (tools/scan_set.py folders).
SVCS=() BASE=
declare -A W C SP FB OV
OWN_FILE=
FOLDERS=$(python3 -I tools/scan_set.py folders --station-dir "$STATION" --store "$TERMINAL_DIR" 2>"$LOCAL/.scan-set.err") \
  || refuse "the service tables: $(tail -1 "$LOCAL/.scan-set.err")"
while IFS=$'\t' read -r s w c sp _st fb ov ident _plan; do
  [ -n "$s" ] || continue
  SVCS+=("$s"); W[$s]=$w C[$s]=$c SP[$s]=$sp FB[$s]=$fb OV[$s]=$ov
  [ -z "$OWN_FILE" ] && [ "$ident" != - ] && OWN_FILE=$ident
done <<< "$FOLDERS"
[ ${#SVCS[@]} -gt 0 ] || refuse "no worked service has a table ($(tail -1 "$LOCAL/.scan-set.err" 2>/dev/null))"
BASE=$(python3 -I tools/scan_set.py base --station-dir "$STATION" 2>/dev/null)
[ -n "$BASE" ] || refuse "no base service"
# The SDR's input, from the radio table's receive-only ale-scan row (tools/sdr_input.py): none named, and ale-scan
# takes the model's default (RSP2 H, RSPdx A). ale-scan refuses a letter the attached model does not have.
SDR_INPUT=
if [ "${GALE_RTLSDR:-0}" != 1 ]; then
  SDR_INPUT=$(python3 -I tools/sdr_input.py 2>&1) || refuse "the radio table's SDR input: ${SDR_INPUT#sdr_input: }"
fi
ANTENNA=()
[ -n "$SDR_INPUT" ] && ANTENNA=(--antenna "$SDR_INPUT")
/bin/rm -f "$LOCAL/.scan-set.err"
# The overflow engine and the spool are the base service's alone, and only when its table allows.
[ "${OV[$BASE]}" = 1 ] || GALE_OVERFLOW=
GALE_OVERFLOW=${GALE_OVERFLOW-127.0.0.1:7374}
# The radio-wide outputs: the launcher's log, the RSP2 trace and ale-scan's WWV directory.
LOG=${GALE_SCAN_LOG:-$LOCAL/ale-scan.log}
# Sample-counter anomalies of the RSP2 stream (lap misreads, re-delivered blocks),
# kept to GALE_RSP2_TRACE_MB MB plus one old file (FILE.1). GALE_RSP2_TRACE= turns it off.
GALE_RSP2_TRACE=${GALE_RSP2_TRACE-$LOCAL/rsp2_trace.log}
export GALE_RSP2_TRACE_MB=${GALE_RSP2_TRACE_MB:-32}
GALE_WWV_DIR=${GALE_WWV_DIR:-$LOCAL/wwv}
# The data store. The outputs set under it are used only when it is a mount point, not
# mounted read-only, and a real write (create, write with fsync, hard link, delete) succeeds in each
# of their directories within GALE_STORE_PROBE_SECS; otherwise all of them go to their
# local/ defaults for the whole run. While the run uses the store it is checked the same
# way every GALE_STORE_WATCH_SECS (watch_store below). For HOLD_SECS after a failure the
# watch saw ($MARKER), a start goes to local/ without checking the store at all.
STORE=${GALE_STORE:-/srv/greybeard-store}
while [[ $STORE == ?*/ ]]; do STORE=${STORE%/}; done     # /srv/greybeard-store/ matches too
secs() { [[ ${!1:-} =~ ^[1-9][0-9]{0,5}$ ]] && echo "${!1}" || echo "$2"; }   # VAR DEFAULT
PROBE_SECS=$(secs GALE_STORE_PROBE_SECS 10)
WATCH_SECS=$(secs GALE_STORE_WATCH_SECS 30)
GRACE_SECS=$(secs GALE_STORE_GRACE_SECS 110)
HOLD_SECS=3600   # after a failure seen by the watch, starts stay off the store this long
RUNDIR=${XDG_RUNTIME_DIR:-/run/user/$(id -u)}
MARKER=$RUNDIR/ale-scan.store-failed
STORE_VARS=() STORE_DIRS=() STORE_DOWN= WHY=
on_store() {  # VAR WHAT DEFAULT DIR: note an output set under the store (VAR may be W[svc])
  case $4 in "$STORE" | "$STORE"/*) STORE_VARS+=("$1 $2 $3"); STORE_DIRS+=("$4") ;; esac
}
for s in "${SVCS[@]}"; do
  on_store "W[$s]" "$s-words" "${FB[$s]}/words" "${W[$s]}"
  on_store "C[$s]" "$s-captures" "${FB[$s]}/captures" "${C[$s]}"
  on_store "SP[$s]" "$s-spool" "${FB[$s]}/spool" "${SP[$s]}"
done
on_store LOG scan-log "$LOCAL/ale-scan.log" "$(dirname "$LOG")"
on_store GALE_RSP2_TRACE rsp2-trace "$LOCAL/rsp2_trace.log" "$(dirname "$GALE_RSP2_TRACE")"
on_store GALE_WWV_DIR wwv "$LOCAL/wwv" "$GALE_WWV_DIR"
# CMD under timeout, in the background, waited on for at most SECS+3 s: a write blocked
# on a dropped disk can outlast even timeout's KILL, and is then left behind (its output
# to /dev/null) rather than waited on. Status 124 or 137 when it timed out.
deadline() {  # SECS CMD...
  local secs=$1 pid n; shift
  timeout -k 2 "$secs" "$@" </dev/null >/dev/null 2>&1 &
  pid=$!
  for ((n = (secs + 3) * 10; n > 0; n--)); do
    kill -0 "$pid" 2>/dev/null || { wait "$pid"; return; }
    sleep 0.1
  done
  return 124
}
# Sets WHY and fails when the store will not take the run's outputs. Every step that
# touches the store runs under deadline: the mount check, the mount options (written
# to a file under local/, since a command substitution would wait on a hung findmnt)
# and, in each output directory, a write probe that first removes the probe files a
# probe left behind (one given up on), then creates, writes with fsync and deletes one.
store_check() {
  local d o opt opts=$LOCAL/.ale-scan-findmnt.$BASHPID
  deadline "$PROBE_SECS" mountpoint -q "$STORE"
  case $? in
    0) ;;
    124 | 137) WHY="is not writable: the mount check timed out after $PROBE_SECS s"; return 1 ;;
    *) WHY="is not mounted (not a mount point)"; return 1 ;;
  esac
  deadline "$PROBE_SECS" bash -c 'exec findmnt -n -o OPTIONS,FS-OPTIONS -T "$1" > "$2"' findmnt "$STORE" "$opts"
  case $? in
    124 | 137) /bin/rm -f "$opts"; WHY="is not writable: findmnt timed out after $PROBE_SECS s"; return 1 ;;
  esac
  o=$(cat "$opts" 2>/dev/null); /bin/rm -f "$opts"
  for opt in ${o//,/ }; do
    [ "$opt" = ro ] && { WHY="is mounted read-only"; return 1; }
  done
  for d in "${STORE_DIRS[@]}"; do
    # The wrapper ignores TERM so that timeout waits for it and its KILL then takes the
    # whole probe; a wrapper ended by TERM would leave a hung dd behind.
    deadline "$PROBE_SECS" bash -c 'trap "" TERM; mkdir -p -- "$1" && rm -f -- "$1"/.ale-scan-probe.* &&
      f=$1/.ale-scan-probe.$$ &&
      dd if=/dev/zero of="$f" bs=64 count=1 conv=fsync status=none &&
      ln -- "$f" "$f.l" && rm -f -- "$f.l" "$f"' probe "$d"
    case $? in
      0) ;;
      124 | 137) WHY="is not writable: the write probe in $d timed out after $PROBE_SECS s"; return 1 ;;
      *) WHY="is not writable: the write probe in $d failed"; return 1 ;;
    esac
  done
}
# A failure the watch saw less than HOLD_SECS ago keeps this start off the store.
held_off() {
  local t why now
  { read -r t why < "$MARKER"; } 2>/dev/null || return 1
  [[ $t =~ ^[0-9]+$ ]] || return 1
  now=$(date +%s)
  [ $((now - t)) -lt "$HOLD_SECS" ] || return 1
  WHY="failed $(( (now - t) / 60 )) min ago (${why:-reason not kept}); not probed again until"
  WHY+=" $((HOLD_SECS / 60)) min after that failure"
}
if [ ${#STORE_VARS[@]} -gt 0 ] && { held_off || ! store_check; }; then
  for s in "${STORE_VARS[@]}"; do
    read -r var what def <<< "$s"
    printf -v "$var" %s "$def"
    STORE_DOWN+="${STORE_DOWN:+, }$what $def"
  done
  STORE_VARS=() STORE_DIRS=()
elif [ ${#STORE_VARS[@]} -gt 0 ]; then
  /bin/rm -f "$MARKER"    # older than HOLD_SECS, and the store passed its checks
fi
declare -A ON_STORE
LOG_ON_STORE=
for v in "${STORE_VARS[@]}"; do
  read -r var _ <<< "$v"
  ON_STORE[$var]=yes
  [ "$var" = LOG ] && LOG_ON_STORE=yes
done
DIRS=("$(dirname "$LOG")" "$GALE_WWV_DIR")
for s in "${SVCS[@]}"; do
  DIRS+=("${W[$s]}" "${C[$s]}" "${SP[$s]}" "${FB[$s]}/words" "${FB[$s]}/captures" "${FB[$s]}/results" "${FB[$s]}/spool")
done
[ -n "$GALE_RSP2_TRACE" ] && DIRS+=("$(dirname "$GALE_RSP2_TRACE")")
mkdir -p "${DIRS[@]}" || { echo "[ale_scan_alpha] cannot create ${DIRS[*]}" >&2; exit 1; }
if [ -n "$GALE_RSP2_TRACE" ]; then export GALE_RSP2_TRACE; else unset GALE_RSP2_TRACE; fi
# The control socket: on by default, GALE_CONTROL= turns it off.
GALE_CONTROL=${GALE_CONTROL-$RUNDIR/ale-scan.sock}
CONTROL=()
[ -n "$GALE_CONTROL" ] && CONTROL=(--control "$GALE_CONTROL")
say() { echo "[ale_scan_alpha] $(date -u +%Y-%m-%dT%H:%M:%SZ) $*" | tee -a "$LOG" >&2; }
[ -n "$STORE_DOWN" ] && say "STORE NOT MOUNTED: $STORE $WHY; writing to the repo instead: $STORE_DOWN"

# The store passed: what each service's fallback wrote while it was down goes into it now,
# before anything writes either side (the core reads only the store). Captures and results
# go in too, unless the station's engine is writing to a fallback now (it is restarted below,
# and its own start moves them). Each set has a lock of its own in the service's fallback
# folder (captures: shared with the station engine's start), taken with a short wait: a
# catch-up that holds it (hung on the store) makes this pass skip that set with one line.
ENGINE_ON_FALLBACK=
grep -q '"captures_dir":"[^"]*fallback' local/engine_status.json 2>/dev/null && ENGINE_ON_FALLBACK=yes
LOCK_WAIT=10
catch_up() {  # LOCK WHAT ARGS...
  local lock=$1 what=$2; shift 2
  local secs; secs=$(secs GALE_STORE_CATCHUP_SECS 600)
  deadline "$secs" bash -c 'out=$2; flock -E 75 -w "$0" "$1" python3 -I tools/store_catchup.py "${@:3}" \
    > "$out" 2>&1' "$LOCK_WAIT" "$lock" "$LOCAL/.catchup.out" "$@"
  case $? in
    0) say "$(cat "$LOCAL/.catchup.out" 2>/dev/null)" ;;
    75) say "catch-up: $what skipped (another catch-up holds $lock); the next start moves it" ;;
    124 | 137) say "catch-up: $what not done within $secs s; the rest moves at the next start" ;;
    *) say "$(cat "$LOCAL/.catchup.out" 2>/dev/null || echo "catch-up: $what failed")" ;;
  esac
  /bin/rm -f "$LOCAL/.catchup.out"
}
RESTART_ENGINE=
for s in "${SVCS[@]}"; do
  CU=()
  [ -n "${ON_STORE[W[$s]]:-}" ] && CU+=(--words "${FB[$s]}/words/words" "${W[$s]}/words")
  [ -n "${ON_STORE[SP[$s]]:-}" ] && CU+=(--files "${FB[$s]}/spool" "${SP[$s]}" --files "${FB[$s]}/spool/bad" "${SP[$s]}/bad")
  [ ${#CU[@]} -gt 0 ] && catch_up "${FB[$s]}/.catchup-words.lock" "$s words and spool" "${CU[@]}"
  if [ -n "${ON_STORE[C[$s]]:-}" ]; then
    if [ -z "$ENGINE_ON_FALLBACK" ]; then
      catch_up "${FB[$s]}/.catchup-captures.lock" "$s captures" --captures "${FB[$s]}/captures" "${C[$s]}" \
        --results "${FB[$s]}/results" "${C[$s]}"
    else
      RESTART_ENGINE=yes
    fi
  fi
done
# The station's engine still writing captures to a fallback while the store is back: a
# restart moves them and puts it on the store (nothing is being decoded yet).
if [ -n "$RESTART_ENGINE" ]; then
  say "the station engine is on a fallback for captures; restarting it onto the store"
  systemctl --user try-restart ale-engine.service 2>/dev/null
fi

# The store failing mid-run (dropped off the bus, ext4 gone read-only): one STORE FAILED
# line to stderr (the journal) and to local/ale-scan.log, the marker for the next starts,
# USR1 to the launcher, and TERM to ale-scan, which ends its visit as on a stop. The
# launcher exits 75 once the pipeline is done; systemd restarts it (Restart=on-failure)
# and the start falls back to local/. If a write blocked on the dead device keeps the
# pipeline from ending, ale-scan and daylog.py get KILL after GALE_STORE_GRACE_SECS; if
# the launcher is still there 5 s later, the watch stops sdrplay.service, writes the
# "stopped" line the launcher's exit would have, and kills it.
note() { echo "[ale_scan_alpha] $(date -u +%Y-%m-%dT%H:%M:%SZ) $*" | tee -a "$LOCAL/ale-scan.log" >&2; }
# GALE_SDRPLAY_SYSTEM=1 (scripts/install.sh): systemd runs sdrplay.service from the start of the computer.
# The launcher then does not start, stop or reset it, and needs no sudo.
stop_sdrplay() {
  [ "${GALE_SDRPLAY_SYSTEM:-0}" = 1 ] && return 0
  sudo -n systemctl stop sdrplay.service 2>/dev/null
  [ "$(systemctl is-active sdrplay.service)" = failed ] && sudo -n systemctl reset-failed sdrplay.service
}
watch_store() {  # MAIN_PID
  local main=$1 s=
  trap 'kill "$s" 2>/dev/null; exit 0' TERM
  while :; do
    sleep "$WATCH_SECS" </dev/null >/dev/null 2>&1 &
    s=$!
    wait "$s"
    store_check && continue
    note "STORE FAILED: $STORE $WHY; ending this run, the restart writes to the repo (local/)"
    echo "$(date +%s) $WHY" > "$MARKER" 2>/dev/null || note "cannot write $MARKER"
    kill -USR1 "$main"
    pkill -TERM -P "$main" -x ale-scan
    sleep "$GRACE_SECS" </dev/null >/dev/null 2>&1 & s=$!; wait "$s"
    kill -0 "$main" 2>/dev/null || exit 0    # the launcher has ended (or was ended)
    note "run did not end $GRACE_SECS s after STORE FAILED: KILL to ale-scan and daylog.py"
    pkill -KILL -P "$main" -x ale-scan; pkill -KILL -P "$main" -f 'tools/daylog[.]py'
    sleep 5 </dev/null >/dev/null 2>&1 & s=$!; wait "$s"
    kill -0 "$main" 2>/dev/null || exit 0
    stop_sdrplay
    [ "${GALE_RTLSDR:-0}" = 1 ] || note "stopped; sdrplay.service $(systemctl is-active sdrplay.service); KILL to the launcher"
    kill -KILL "$main"
    exit 0
  done
}

TUNNEL= WATCH=
cleanup() {
  [ -n "$WATCH" ] && kill "$WATCH" 2>/dev/null
  [ -n "$TUNNEL" ] && kill "$TUNNEL" 2>/dev/null
  stop_sdrplay
  [ "${GALE_RTLSDR:-0}" != 1 ] || return 0
  say "stopped; sdrplay.service $(systemctl is-active sdrplay.service)"
}
trap cleanup EXIT
trap 'exit 143' INT TERM
# After STORE FAILED, the launcher's own last lines go to local/ when its log was on the store.
trap '[ -n "$LOG_ON_STORE" ] && LOG=$LOCAL/ale-scan.log; exit 75' USR1
if [ ${#STORE_VARS[@]} -gt 0 ]; then
  watch_store $$ &
  WATCH=$!
  say "store $STORE in use (write probe passed), checked every $WATCH_SECS s"
fi

if [ "${GALE_SDRPLAY_SYSTEM:-0}" != 1 ] && [ "$(systemctl is-enabled sdrplay.service 2>/dev/null)" = enabled ]; then
  say "refusing: sdrplay.service is enabled (it must stay disabled)"; exit 1
fi
# The RSP2 has one owner: a launcher holds this lock for its run (ale-scan inherits it, so
# it is free only once ale-scan is gone too). systemd runs one ale-scan; this covers a
# launcher run by hand beside it.
RSP2_LOCK=$RUNDIR/ale-scan.rsp2.lock
if ! { exec {RSP2_FD}>>"$RSP2_LOCK" && flock -w "$(secs GALE_RSP2_LOCK_SECS 150)" "$RSP2_FD"; }; then
  say "refusing: another scanner holds the RSP2 ($RSP2_LOCK)"; exit 1
fi
if pgrep -x wwv_live >/dev/null || pgrep -f '[r]sp2_stream.py' >/dev/null; then
  say "refusing: another program (wwv_live / rsp2_stream) has the radio"; exit 1
fi
if [ "${GALE_SDRPLAY_SYSTEM:-0}" != 1 ]; then
  sudo -n systemctl reset-failed sdrplay.service 2>/dev/null
  sudo -n systemctl start sdrplay.service || { say "cannot start sdrplay.service"; exit 1; }
  sleep 2
fi

if [ "${GALE_OWN_LINK:-0}" = 1 ]; then
  ssh -N -o BatchMode=yes -o ExitOnForwardFailure=yes -o ServerAliveInterval=15 -o ServerAliveCountMax=3 \
    -L "${GALE_OVERFLOW:-127.0.0.1:7374}:127.0.0.1:$PORT" ale-overflow &
  TUNNEL=$!
  sleep 2
  kill -0 "$TUNNEL" 2>/dev/null || { say "own link to compute did not come up; decoding here instead"; TUNNEL=; }
elif [ -n "$GALE_OVERFLOW" ]; then
  LINK=$(systemctl --user is-active ale-engine-link.service 2>/dev/null)
  [ "$LINK" = active ] || say "ale-engine-link.service is ${LINK:-unknown}; no overflow engine until it is up"
fi
ENGINE=$(systemctl --user is-active ale-engine.service 2>/dev/null)
[ "$ENGINE" = active ] || say "ale-engine.service (the station's engine) is ${ENGINE:-unknown}; decoding in ale-scan until it is up"
OWN=()
[ -n "$OWN_FILE" ] && OWN=(--own "$OWN_FILE")
WORKED=$(IFS=,; echo "${SVCS[*]}")

WWV=()
[ -x "$WWV_LIVE" ] && WWV=(--wwv-live "$WWV_LIVE") || say "no wwv_live at $WWV_LIVE: host clock only"
# WWV off by file (Alex, 2026-12-01: "The wwv needs to be disabled while we proof the rest of the system"): while
# local/scan/wwv-off is there every ale-scan run of this start gets --no-wwv: no clock-sync block, so the scan never
# leaves the ALE channels for WWV. --fresh now removes the file it wrote (ROADMAP landing order item 9), so WWV runs;
# a file of an operator's own stays until the operator removes it.
if [ -f "$SCANDIR/wwv-off" ]; then
  WWV+=(--no-wwv)
  say "WWV off: no clock-sync block in this start ($SCANDIR/wwv-off, set by --fresh)"
fi

# A stop (systemd signals every process of the unit) ends ale-scan's visit, and ale-scan
# then waits for the engine to finish it, whose last words still come out: the day log
# ignores the signal and ends when ale-scan does (end of its input). This shell runs its
# TERM trap only once the pipeline is done.
run_scan() {  # PLAN [extra ale-scan options]
  local plan=$1 fb=() s; shift
  # Each service's words to its own day log, never another's; a word of no service here is
  # dropped. Words elsewhere fall back to the service's fallback when their file stops taking
  # writes; on the store each line is also synced to the disk.
  fb=(--base-service "$BASE" --fallback "${FB[$BASE]}/words/words")
  [ -n "${ON_STORE[W[$BASE]]:-}" ] && fb+=(--fsync)
  for s in "${SVCS[@]}"; do
    [ "$s" = "$BASE" ] && continue
    fb+=(--service "$s" "${W[$s]}/words" --service-fallback "$s" "${FB[$s]}/words/words")
    [ -n "${ON_STORE[W[$s]]:-}" ] && fb+=(--service-fsync "$s")
  done
  # The overflow engine's captures and the spool are the base service's.
  local route=(--results "${C[$BASE]}" --results-fallback "${FB[$BASE]}/results"
               --verdicts-fallback "${FB[$BASE]}/captures")
  [ "${OV[$BASE]}" = 1 ] && route+=(--spool "${SP[$BASE]}" --spool-fallback "${FB[$BASE]}/spool")
  [ -n "$GALE_OVERFLOW" ] && route+=(--overflow-engine "$GALE_OVERFLOW")
  [ "${C[$BASE]}" = "${FB[$BASE]}/captures" ] && route+=(--remote-results "${FB[$BASE]}/results")
  local peer=()
  [ -n "${GALE_CONTROL_PEER_UNIT:-}" ] && [ ${#CONTROL[@]} -gt 0 ] && peer=(--control-peer-unit "$GALE_CONTROL_PEER_UNIT")
  local lag=()
  [ -n "${GALE_SCAN_LAG_FILE:-}" ] && lag=(--lag-file "$GALE_SCAN_LAG_FILE")
  build/ale-scan "${lag[@]}" "${ANTENNA[@]}" --plan "$plan" --plan-dir "$SCANDIR" --services "$WORKED" --default-service "$BASE" \
    --engine "127.0.0.1:$PORT" "${route[@]}" "${WWV[@]}" --wwv-dir "$GALE_WWV_DIR" \
    "${CONTROL[@]}" "${peer[@]}" "${OWN[@]}" -v "$@" \
    2>> "$LOG" | (trap '' INT TERM HUP; exec python3 -I tools/daylog.py "${W[$BASE]}/words" "${fb[@]}")
  return "${PIPESTATUS[0]}"
}

# The scan set now, from the tables and the operator's list (tools/scan_set.py build): sets
# SPLAN, SMODE (scan, or net in a net slot) and STOP (0: no slot end).
scan_now() {
  local out
  out=$(python3 -I tools/scan_set.py build --station-dir "$STATION" 2>"$LOCAL/.scan-set.err") \
    || { say "refusing: the scan set: $(tail -1 "$LOCAL/.scan-set.err")"; exit 2; }
  SPLAN= SMODE= STOP= SCANNED=
  for kv in $out; do
    case $kv in plan=*) SPLAN=${kv#plan=} ;; mode=*) SMODE=${kv#mode=} ;; stop=*) STOP=${kv#stop=} ;; scanned=*) SCANNED=${kv#scanned=} ;; esac
  done
  SUMMARY=$(tail -1 "$LOCAL/.scan-set.err")
  /bin/rm -f "$LOCAL/.scan-set.err"
}

# One start without an opening WWV block. Older writers leave just minutes.
# Only report a known reason, never arbitrary marker text.
DEFER=()
if [ -f "$SCANDIR/wwv-defer-once" ]; then
  read -r -n 32 defer_m defer_source < "$SCANDIR/wwv-defer-once" || true
  case "${defer_source:-}" in
    leg) reason="leg WWV deferral" ;;
    fresh) reason="--fresh restarted it for a new build or launcher" ;;
    *) reason="one-shot WWV deferral" ;;
  esac
  /bin/rm -f "$SCANDIR/wwv-defer-once"
  if [[ "${defer_m:-}" =~ ^[0-9]{1,4}$ ]] && [ "$defer_m" -gt 0 ]; then
    DEFER=(--wwv-defer-mins "$defer_m")
    say "this start skips its opening WWV block: none for $defer_m min ($reason)"
  fi
fi

say "services worked: $WORKED (base $BASE), engine 127.0.0.1:$PORT, overflow ${GALE_OVERFLOW:-none}, control ${GALE_CONTROL:-off}, $(cat DEPLOYED_COMMIT 2>/dev/null)"
while :; do
  scan_now
  say "scan set: $(basename "$SPLAN") ($SCANNED) $SMODE${STOP:+$([ "$STOP" != 0 ] && echo " until $(date -u -d "@$STOP" +%H:%MZ)")}: $SUMMARY"
  if [ "$STOP" = 0 ]; then
    run_scan "$SPLAN" --max-hold-secs 600 "${DEFER[@]}" "$@"
    rc=$?
    say "ale-scan exited $rc"
    exit "$rc"
  fi
  if [ "$SMODE" = net ]; then
    run_scan "$SPLAN" --stop-at "$STOP" --no-wwv --max-hold-secs 3600 "$@"
  else
    run_scan "$SPLAN" --stop-at "$STOP" --max-hold-secs 600 "${DEFER[@]}" "$@"
  fi
  rc=$?     # ale-scan's status (the if's last command): read before anything else runs, or a failed slot reads 0
  DEFER=()  # the first run of this start only
  say "slot ended (ale-scan exit $rc)"
  [ "$rc" = 0 ] || exit "$rc"
done
