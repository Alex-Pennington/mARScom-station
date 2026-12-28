#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
#
# The test procedure as a menu (docs/test-procedure.md). Run it on saga from the greybeard-ale checkout:
#
#   scripts/test-menu.sh          the menu
#   scripts/test-menu.sh N        run choice N once and exit with its code (1 to 10)
#   scripts/test-menu.sh 10       the idle CPU notice check alone (tools/idle_cpu_leg.py), on both kiosks; it keys nothing
#   scripts/test-menu.sh eN STATION   the engineering kiosk's choice eN (e1 to e14) on STATION (gangleri or har),
#                                 from the station's own checkout; one exit code; it asks nothing
#   scripts/test-menu.sh e4 STATION --since UTC   e4 on the recordings since UTC (rx_passband.py --since)
#   scripts/test-menu.sh e3 STATION --input A|C   e3 on the SDR's input A or C, that run only (the RSPdx comparison)
#   scripts/test-menu.sh e15      #133 on both stations (tools/eng_pair.py)
#   scripts/test-menu.sh e15 --cross har|gangleri   cross-station coupling: that station keys the sweep, the other
#                                 station's SDR records it (tools/eng_pair.py --cross)
#   scripts/test-menu.sh e16 [--since D]   every dev and tester station's ALE word logs compared over the last D
#                                 (default 24h), from saga (tools/station_logs_compare.py); it keys nothing
#   scripts/test-menu.sh first-send-live --station gangleri|har   alone, under 300s from boot (root mount on LUKS).
#   Never queue this reboot. A person at the host must enter the disk passphrase on encrypted stations.
#   scripts/test-menu.sh steps NAME...   choice 6's station steps by name, alone or in series, with choice 6's
#                                 refusals and its end (EMCON, ALE answers, grants off, WWV back); tools/harness.py
#   scripts/test-menu.sh 6        the test: --fresh Gangleri, --fresh Har (WWV blocks held off on each station after its
#                                 --fresh, given back at the end), T2 on both, T3, the ALE leg, the
#                                 station-runs-itself step (stage 5), the EMCON step (stage 5), the RLSU step (stage 6),
#                                 the station voice step, then EMCON, ALE answers and standing grants off on both
#                                 stations (pass or fail); one exit code; it asks nothing
#
# Stations installed by scripts/install.sh (~/.local/state/marscom-install/installed.record) take choices 2, 3, 4,
# steps fresh-* and the first two steps of choice 6 and mode-matrix by their own route: tools/fresh_station.py run sets
# each up by scripts/install.sh --fresh from the operator's station files, and the old deploy is never sent to them.
# Choice 6 and mode-matrix judge them by install.sh --verify and the index's pins (tools/station_read.py) and walk T3
# from saga (agent_walk.py t3 --from-saga). T0 and T1 are the same for every station: run here, or
# reused. docs/test-procedure.md, "Installed stations".
#
# Before anything runs, the menu brings its own checkout to saga's main: it fetches saga, then fast-forwards
# main, or moves a detached checkout to saga/main, and sets .ai-rules to the commit main records. A tracked
# file changed (except valid generated mode results at the current commit), a local commit not on saga's main, or another branch:
# it refuses with exit 2 and runs nothing.
# Each choice ends with its exit code and log under local/test-menu/. Published runs use their run ID.
# Station state is read over ssh only. Nothing here types or prints a station's call or address: the
# summaries it shows are masked where they are written, and the reads below print times and states only.
set -uo pipefail

REPO=$(cd "$(dirname "$0")/.." && pwd)
TMPDIR=$(realpath -m -- "${CLAUDE_JOB_DIR:-$REPO/.t}/tmp") || exit 2
case "$TMPDIR/" in
  /tmp/*|/var/tmp/*|/dev/shm/*) echo "REFUSED: menu: unsafe TMPDIR $TMPDIR" >&2; exit 2 ;;
esac
export TMPDIR TMP="$TMPDIR" TEMP="$TMPDIR"
mkdir -p -m 700 -- "$TMPDIR" && [[ -w $TMPDIR && -x $TMPDIR ]] || {
  echo "REFUSED: menu: cannot prepare TMPDIR $TMPDIR" >&2
  exit 2
}
PIN_HEADER=
LOGDIR=$REPO/local/test-menu
mkdir -p "$LOGDIR"
STATE=/var/lib/gale-roundtrip
UNITS="gale-roundtrip.service gale-roundtrip-preflight.service"
SSH=(ssh -o BatchMode=yes -o ConnectTimeout=10 -o ServerAliveInterval=30)

on() { local h=$1; shift; "${SSH[@]}" "$h" "$@"; }

# ---- link quality (#190): a miss on the air that the stations' own records show to be link quality ----
# Alex, 2026-12-10: "file the failure as link quality to be tested but not failed until tested on air." A leg
# (tools/link_quality.py) prints "LINK QUALITY (to test on air, #190): <station pair>: <what>: <evidence line>" for a step
# whose sender keyed and whose receiver's decoder had nothing decodable for it, and does not fail for it; every other
# failure still fails. The menu keeps each such line from every step's output and lists them all in choice 6's steps.
LINK_QUALITY_PREFIX="LINK QUALITY (to test on air, #190): "
LINK_QUALITY=()
lq_collect() {  # TEXT: keep each link quality line of a step's output
  local l
  while IFS= read -r l; do
    case $l in "$LINK_QUALITY_PREFIX"*) LINK_QUALITY+=("$l") ;; esac
  done <<<"$1"
}
lq_list() {  # the run's summary: every link quality line, or none
  local l
  echo "== link quality, to test on air (#190): ${#LINK_QUALITY[@]} step(s) logged, not failed"
  for l in ${LINK_QUALITY[@]+"${LINK_QUALITY[@]}"}; do echo "$l"; done
}

# ---- the menu's own checkout, at saga's main before anything runs ----

refuse_checkout() { echo "REFUSED: menu: $*: restore a clean checkout of saga/main and retry"; exit 2; }

# Defer checkout banners across the fast-forward re-exec so a deployment refusal comes first.
checkout_note() {
  case ${MENU_CHOICE:-} in
    5|6|9|10|mode-matrix|mode-steps|steps|e*) export MENU_NOTES="${MENU_NOTES:-}$1"$'\n' ;;
    *) echo "$1" ;;
  esac
}

# The submodule pointer is not a change: the menu runs nothing from .ai-rules and moves it to the commit main
# records (its own commits stay in its own repository). A change to a file inside it is: refused.
self_update() { self_update_attempt first "$@"; }

self_update_attempt() {
  local attempt=$1
  shift
  local g=(git -C "$REPO") target head br sub rec cur moved=
  "${g[@]}" rev-parse --is-inside-work-tree >/dev/null 2>&1 || refuse_checkout "$REPO is not a git checkout"
  timeout 8 "${g[@]}" fetch --quiet --no-tags saga "+refs/heads/main:refs/remotes/saga/main" 2>/dev/null \
    || refuse_checkout "cannot fetch saga's main into $REPO"
  target=$("${g[@]}" rev-parse --verify --quiet "refs/remotes/saga/main^{commit}") || refuse_checkout "no saga/main"
  head=$("${g[@]}" rev-parse --verify --quiet "HEAD^{commit}") || refuse_checkout "$REPO has no HEAD commit"
  # Menu runs publish in separate results worktrees. Only standalone recordings
  # can leave generated tables or pending summaries here. Keep them across runs at one tip.
  if [ "$head" != "$target" ]; then
    local why
    why=$(python3 -I "$REPO/tools/fresh_station.py" check-mode-results) || {
      echo "REFUSED: menu: ${why:-cannot check for unpublished mode results}"
      exit 2
    }
  fi
  local changes
  changes=$("${g[@]}" status --porcelain --untracked-files=no --ignore-submodules=all) || refuse_checkout "cannot read checkout status"
  if [[ "$changes" == " M docs/mode-table.jsonl" || "$changes" == " M docs/mode-table.md" ||
        "$changes" == $' M docs/mode-table.jsonl\n M docs/mode-table.md' ]]; then
    python3 -I "$REPO/tools/mode_table.py" check >/dev/null || refuse_checkout "invalid mode table"
  elif [ -n "$changes" ]; then
    refuse_checkout "a tracked file is changed in $REPO ($(head -n 3 <<<"$changes" | tr '\n' ' '))"
  fi
  br=$("${g[@]}" symbolic-ref --quiet --short HEAD) || br=
  [ -z "$br" ] || [ "$br" = main ] || refuse_checkout "$REPO is on branch $br, not main"
  "${g[@]}" merge-base --is-ancestor "$head" "$target" \
    || refuse_checkout "$REPO holds a local commit not on saga's main (HEAD ${head:0:12}, saga/main ${target:0:12})"
  # .ai-rules: the commit main records, read before anything moves; a change inside it refuses
  sub=; rec=
  if [ -f "$REPO/.gitmodules" ] && "${g[@]}" config -f .gitmodules --get-regexp '^submodule\..*\.path$' 2>/dev/null | grep -q ' \.ai-rules$'; then
    rec=$("${g[@]}" ls-tree "$target" .ai-rules | awk '$2 == "commit" {print $3}')
    if [ -n "$rec" ] && [ -e "$REPO/.ai-rules/.git" ]; then
      sub=1
      cur=$(git -C "$REPO/.ai-rules" rev-parse --verify --quiet "HEAD^{commit}") || cur=
      if [ "$cur" != "$rec" ] && [ -n "$(git -C "$REPO/.ai-rules" status --porcelain --untracked-files=no)" ]; then
        refuse_checkout "a tracked file is changed inside $REPO/.ai-rules; it cannot be set to the commit main records"
      fi
    elif [ -n "$rec" ]; then
      sub=init
    fi
  fi
  if [ "$head" != "$target" ]; then
    local move reason error lock i
    if [ "$br" = main ]; then
      move=(merge --ff-only --quiet --no-overwrite-ignore)
      reason="main did not fast-forward to saga/main"
    else
      move=(checkout --quiet --detach --no-overwrite-ignore)
      reason="the checkout did not move to saga/main"
    fi
    if ! error=$(LC_ALL=C "${g[@]}" "${move[@]}" "$target" 2>&1); then
      [[ "$attempt" == first ]] || refuse_checkout "$reason after retry: $error"
      printf '%s; retrying once: %s\n' "$reason" "$error" >&2
      lock=$("${g[@]}" rev-parse --path-format=absolute --git-path index.lock) || refuse_checkout "$reason: $error"
      for ((i=0; i<20; i++)); do
        [[ -e "$lock" ]] || break
        sleep 0.1
      done
      # Fetch again and repeat every guard, including the target's .ai-rules pin.
      self_update_attempt retry "$@"
      return
    fi
    [[ -z "$error" ]] || echo "$error"
    moved=1
    checkout_note "checkout: $REPO moved ${head:0:12} -> saga/main ${target:0:12}"
  fi
  case $sub in
    1) if [ "$(git -C "$REPO/.ai-rules" rev-parse HEAD)" != "$rec" ]; then
         git -C "$REPO/.ai-rules" cat-file -e "$rec^{commit}" 2>/dev/null || git -C "$REPO/.ai-rules" fetch --quiet origin 2>/dev/null
         git -C "$REPO/.ai-rules" checkout --quiet --detach "$rec" 2>&1 \
           || refuse_checkout ".ai-rules did not move to ${rec:0:12}, the commit main records"
         checkout_note "checkout: .ai-rules set to ${rec:0:12}, the commit main records"
       fi ;;
    init) "${g[@]}" submodule update --init --quiet -- .ai-rules 2>&1 \
            || refuse_checkout ".ai-rules could not be set up at ${rec:0:12}, the commit main records"
          checkout_note "checkout: .ai-rules set up at ${rec:0:12}, the commit main records" ;;
  esac
  if [ -n "$moved" ]; then   # run the menu as saga's main has it
    exec env GALE_MENU_MOVED=1 bash "$REPO/scripts/test-menu.sh" "$@"
  fi
  checkout_note "checkout: $REPO at saga/main ${target:0:12}"
}

# busy [STATION...]: print "STATION UNIT" for each round-trip unit running (both stations when none is named);
# exit 0 when none, 1 when one runs, 2 unknown
busy() {   # tools/station_read.py --only busy: the one copy of this check (choice 6 finding 6)
  python3 -I "$REPO/tools/station_read.py" --only busy "$@"
}

# eng_marker: print "STATION: ..." for each station in the engineering take-over (its marker
# /run/greybeard-eng/active, tools/eng_takeover.py) or that cannot be asked, on both stations;
# exit 0 when none is, 1 when one is, 2 when one cannot be asked. Choices 5 and 6 refuse (exit 2) unless it is 0.
ENG_MARKER=/run/greybeard-eng/active
eng_marker() {   # tools/station_read.py --only eng: the one copy of this check (choice 6 finding 6)
  python3 -I "$REPO/tools/station_read.py" --only eng
}

# eng_after_reboot STATION: after a reboot in the engineering take-over, its saved state waits (eng_takeover.py
# status exit 5): leave --after-reboot sets the dial back through the station controller and removes it. One line
# out; it never stops the choice.
eng_after_reboot() {
  local out
  # shellcheck disable=SC2016  # the station's shell expands $? and the tilde
  out=$(on "$1" 'T=~/greybeard-ale/tools/eng_takeover.py; python3 -I $T status >/dev/null 2>&1; [ $? != 5 ] || sudo -n python3 -I $T leave --after-reboot 2>&1 | tail -n 1' < /dev/null 2>/dev/null)
  [ -z "$out" ] || echo "$1: engineering take-over, after a reboot: $out"
  return 0
}

# Stations set up by scripts/install.sh. INSTALLED is set by detect_layout when both are.
INSTALLED=
INSTALL_REASONS=

# find_chrome: the Chromium that drives an installed station's screen here (agent_walk.py): GALE_CHROME, else the
# newest headless shell under ~/greybeard-ale/.t/pw; exported; 2 when neither is an executable file
find_chrome() {
  local p
  if [ -z "${GALE_CHROME:-}" ]; then
    for p in "$HOME"/greybeard-ale/.t/pw/chromium_headless_shell-*/chrome-headless-shell-linux64/chrome-headless-shell; do
      [ -x "$p" ] && GALE_CHROME=$p
    done
  fi
  [ -n "${GALE_CHROME:-}" ] && [ -f "$GALE_CHROME" ] && [ -x "$GALE_CHROME" ] || return 2
  export GALE_CHROME
}

# view_start: the live page of the walks on installed stations (agent_walk.py view; mARScom-web). It tells its ssh
# command and URL on the terminal alone: with no terminal there is no view, for they must not reach a log. Its stdin is
# the menu's shell, so it ends with it, and it never holds the station lock. It never fails a run.
view_start() {
  [ -n "$INSTALLED" ] && [ -z "${GALE_VIEW:-}" ] || return 0
  { : >/dev/tty; } 2>/dev/null || return 0
  coproc VIEW { exec 8>&-; exec python3 -I "$REPO/tools/agent_walk.py" view 2>/dev/null; }
  if { read -r -t 10 GALE_VIEW <&"${VIEW[0]:-}"; } 2>/dev/null && [ -S "$GALE_VIEW" ]; then
    export GALE_VIEW
  else
    unset GALE_VIEW
  fi
}

# detect_layout: 0 with INSTALLED set (empty: the old deploy), 2 and a REFUSED line when the stations are mixed,
# cannot be asked, or an installed one is not as installed (tools/station_read.py --layout; read only)
detect_layout() {  # [quiet] [STEPS]: say nothing when the stations are fit; STEPS: what the run does, so that a station a
  local out rc       # fresh step sets up first need not be fit now
  out=$(python3 -I "$REPO/tools/station_read.py" --layout ${2:+--layout-for "$2"}); rc=$?
  INSTALLED=
  INSTALL_REASONS=
  case $rc:${out%%$'\n'*} in
    0:deployed) return 0 ;;
    0:installed) if ! find_chrome; then
                   echo "REFUSED: menu: station setup NOT RUN, nothing was changed: no Chromium here for the stations' screens: set GALE_CHROME to an executable one (none under ~/greybeard-ale/.t/pw)"
                   return 2
                 fi
                 INSTALLED=1; INSTALL_REASONS=${out#*$'\n'}
                 [ "${1:-}" = quiet ] || printf '== stations installed by scripts/install.sh\n%s\n' "$INSTALL_REASONS"
                 return 0 ;;
  esac
  echo "REFUSED: menu: station setup NOT RUN, nothing was changed: ${out//$'\n'/; }"
  return 2
}

# station_route STATION: "installed" or "deployed", which fresh setup it takes; 2 and a REFUSED line when it cannot
# be asked
station_route() {
  python3 -I "$REPO/tools/station_read.py" --route "$1"
}

# har_dummy: Har's DUMMY LOAD, from Har's core steps (read only): "ok WRITTEN" when it holds, "none" when it
# does not; nothing when it cannot be read. It holds until cleared or the antenna setup changes, never by
# time (ROADMAP 4.1 rule 8), so there is no time left to read.
har_dummy() {
  on har python3 -I - 2>/dev/null <<'EOF'
import json, socket, sys
s = socket.create_connection(("127.0.0.1", 4100), 10)
s.sendall(b'{"cmd":"steps"}\n')
b = b""
while not b.endswith(b"\n"):
    c = s.recv(1 << 20)
    if not c:
        break
    b += c
d = ((json.loads(b).get("steps") or {}).get("dummy_load") or {})
if d.get("ok") is not True or not d.get("written"):
    print("none")
    sys.exit()
print("ok", d["written"])
EOF
}

last_fresh_log() {  # newest real --fresh log for a station on saga
  ls -1t "$REPO"/local/fresh/"$1"-*Z.log 2>/dev/null | head -n 1
}

# ---- the choices: each prints to stdout and returns its exit code ----

c_status() {
  local rc=0 b dl
  echo "== round trips"
  b=$(busy); rc=$?
  [ -n "$b" ] && echo "$b" || echo "none running on either station"
  echo "== Har's DUMMY LOAD"
  dl=$(har_dummy)
  case $dl in
    "") echo "cannot be read"; rc=2 ;;
    none) echo "not confirmed (never, cleared, or the antenna setup changed): run choice 4 (fresh Har)" ;;
    *) set -- $dl; echo "confirmed $2; holds until cleared or the antenna setup changes" ;;
  esac
  echo "== last T2"
  local t2
  t2=$(ls -1td "$REPO"/local/fresh/*-t2 2>/dev/null | head -n 1)
  [ -n "$t2" ] && echo "after --fresh: $(head -n 1 "$t2/last.txt" 2>/dev/null) ($t2/last.txt)"
  echo "preflight unit: $(on gangleri "head -n 1 $STATE/preflight.txt" 2>/dev/null || echo none) (gangleri:$STATE/preflight.txt)"
  echo "== last T3"
  echo "$(on gangleri "head -n 1 $STATE/last.txt" 2>/dev/null || echo none) (gangleri:$STATE/last.txt)"
  [ $rc = 1 ] && rc=0   # a running test is a state to report, not a failure of this read
  return $rc
}

c_fresh() {  # STATION...: in order, stopping at the first that is not 0
  local st rc=0 route
  for st in "$@"; do
    echo "== --fresh $st$PIN_HEADER"
    if ! route=$(station_route "$st"); then
      echo "$route"; rc=2
    elif [ "$route" != installed ]; then
      "$REPO/scripts/deploy_station.sh" --fresh --host "$st"
      rc=$?
    elif find_chrome; then   # its T2 opens the station's screen in a browser here
      python3 -I "$REPO/tools/fresh_station.py" run --host "$st"
      rc=$?
    else
      echo "REFUSED: menu: --fresh $st: no Chromium here for the station's screen: set GALE_CHROME to an executable one"
      rc=2
    fi
    echo "--fresh $st: exit $rc; log $(last_fresh_log "$st")"
    [ $rc = 0 ] || { echo "stopped: --fresh $st did not pass"; return $rc; }
  done
  return $rc
}

# c_fresh_end STATION...: choices 2, 3 and 4. A station that --fresh leaves in EMCON, as each start of the core does,
# gets no ALE ANSWER grant; its T2 proves that no grant is on. Every station it deployed still gets choice 6's end step (ale_off_all, for those stations): ALE answers and standing
# grants off, pass or fail, from the trap on every exit path. A station joins ALE_OFF_STATIONS as its --fresh starts;
# one never started (the run stopped before it) is left alone. Alex, 2026-11-30: "The station is never left answering
# calls after a test". It asks nothing. The last lines list each step and its exit.
c_fresh_end() {
  local st rc=0 where i route
  local -a started=() got=()
  for st in "$@"; do   # before anything: the end steps below write to a station
    route=$(station_route "$st") || { echo "$route"; return 2; }
  done
  ale_trap "$1"
  for st in "$@"; do
    started+=("$st")
    ALE_OFF_STATIONS="${started[*]}"
    c_fresh "$st"; rc=$?
    got+=("exit $rc")
    [ $rc = 0 ] || break
  done
  where=$(ale_off_where)
  ale_off_all || { [ $rc != 0 ] || rc=1; }
  ale_untrap
  echo "== steps"
  i=0
  for st in "$@"; do echo "--fresh $st: ${got[$i]:-not run}"; i=$((i + 1)); done
  echo "EMCON left as the start set it on $where (F11 on the screen, then y, releases it): ${EMCON_OFF:-not run}"
  echo "ALE answers off on $where: ${ALE_OFF:-not run}"
  echo "Standing grants off on $where: ${GRANTS_OFF:-not run}"
  return $rc
}

c_t2() {
  # installed stations have no gale-roundtrip-preflight unit: their T2 is the one walked from here
  case $(python3 -I "$REPO/tools/station_read.py" --layout 2>/dev/null | head -n 1) in
    installed) detect_layout || return 2; view_start; c_t2_both; return ;;
  esac
  local b rc
  b=$(eng_marker) || { echo "refused: $b; nothing was run"; return 2; }
  b=$(busy) || { echo "refused: ${b:-a station cannot be asked}"; return 2; }
  echo "== T2: gale-roundtrip-preflight on gangleri"
  on gangleri "sudo -n systemctl start gale-roundtrip-preflight"
  rc=$(on gangleri "systemctl show -p ExecMainStatus --value gale-roundtrip-preflight" 2>/dev/null)
  on gangleri "cat $STATE/preflight.txt"
  echo "summary: gangleri:$STATE/preflight.txt"
  return "${rc:-3}"
}

c_t3_saga() {  # installed stations: the round trip walked from saga (agent_walk.py t3 --from-saga)
  local b dl rc out dir=$REPO/local/test-results/T3
  take_station_lock || return $?   # agent_walk.py does not look: the menu holds the lock for the whole run, T3 too
  b=$(busy) || { echo "refused: ${b:-a station cannot be asked}"; return 2; }
  dl=$(har_dummy)
  case $dl in
    ""|none) echo "refused: Har's DUMMY LOAD is not confirmed or cannot be read"; return 2 ;;
  esac
  echo "== T3: the round trip from saga (agent_walk.py t3 --from-saga)"
  rm -f -- "$dir/last.txt" "$dir/last.json"   # never an earlier run's result
  out=$(python3 -I "$REPO/tools/fresh_station.py" t3 --summary-dir "$dir" 2>&1); rc=$?
  echo "$out"
  lq_collect "$out"
  if [ $rc = 2 ]; then echo "T3 NOT RUN: agent_walk.py refused it (exit 2)"; return 2; fi
  [ $rc = 0 ] || return $rc
  [ -s "$dir/last.txt" ] || { echo "T3 FAILED: the walk exited 0 and wrote no summary"; return 1; }
  if [[ $(cat "$dir/last.txt") == *"both ways, both kiosks through their relays"* ]]; then
    python3 -I "$REPO/tools/mode_table.py" t3 < "$dir/last.json" || return 5
  fi
  echo "summary: $dir/last.txt"
}

c_t3() {  # the round trip alone; choice 6 runs it only after both --fresh runs pass
  local b dl rc out t0 sr ts mt
  if [ -n "$INSTALLED" ]; then c_t3_saga; return; fi
  b=$(busy) || { echo "refused: ${b:-a station cannot be asked}"; return 2; }
  dl=$(har_dummy)
  case $dl in
    ""|none) echo "refused: Har's DUMMY LOAD is not confirmed or cannot be read after --fresh"; return 2 ;;
  esac
  echo "== T3: gale-roundtrip on gangleri (it returns when the run ends)"
  t0=$(on gangleri "date +%s" 2>/dev/null)
  local t3_starting=1  # systemd owns the walk even when its ssh client dies
  on gangleri "sudo -n systemctl start gale-roundtrip"; sr=$?
  t3_starting=
  rc=$(on gangleri "systemctl show -p ExecMainStatus --value gale-roundtrip" 2>/dev/null)
  echo "ExecMainStatus ${rc:-unknown}"
  # tie the result to this run: the unit started, and last.txt was written, at or after the clock read above
  # shellcheck disable=SC2016  # the station's shell expands these
  ts=$(on gangleri 'x=$(systemctl show -p ExecMainStartTimestamp --value gale-roundtrip); [ -n "$x" ] && date -d "$x" +%s' 2>/dev/null)
  mt=$(on gangleri "stat -c %Y $STATE/last.txt" 2>/dev/null)
  case $t0 in ""|*[!0-9]*) echo "T3 FAILED: the station's clock could not be read before the start"; return 1 ;; esac
  if [ "$sr" != 0 ] && { [ -z "$rc" ] || [ "$rc" = 0 ]; }; then
    echo "T3 FAILED: systemctl start gale-roundtrip exited $sr and the unit reports no failing run"; return 1
  fi
  case $ts in ""|*[!0-9]*) echo "T3 FAILED: the unit's start time cannot be read: its result is not shown to be this run's"; return 1 ;; esac
  if [ "$ts" -lt "$t0" ]; then echo "T3 FAILED: the unit's last start ($ts) is before this run's start ($t0): an old result"; return 1; fi
  case $mt in ""|*[!0-9]*) echo "T3 FAILED: last.txt's time cannot be read"; return 1 ;; esac
  if [ "$mt" -lt "$t0" ]; then echo "T3 FAILED: last.txt ($mt) is older than this run's start ($t0): an old result"; return 1; fi
  out=$(on gangleri "cat $STATE/last.txt")
  echo "$out"
  lq_collect "$out"
  # T3 runs on Gangleri. Fold this run's per-leg verdicts into the harness checkout.
  if [[ "$out" == *"both ways, both kiosks through their relays"* ]]; then
    on gangleri "cat $STATE/last.json" | python3 -I "$REPO/tools/mode_table.py" t3 || return 5
  fi
  echo "summary: gangleri:$STATE/last.txt"
  return "${rc:-3}"
}

# A chain owns the station lock through cleanup. Keep a failed gate separate
# from go_on: a quiet station read cannot clear a failed T2.
T2_STOP=
t2_result() {  # RC CHECK
  local result=FAIL
  [ "$1" != 0 ] || return 0
  [ "$1" != 2 ] || result=REFUSED
  T2_STOP=1
  echo "stopped: T2 gate $result ($2, exit $1); no further keyed steps"
  return "$1"
}

chain_fresh() {
  c_fresh "$1"
  t2_result "$?" "--fresh $1 including T2"
}

c_t2_both() {  # T2 from saga on both stations, read only, with the bare files' addresses (fresh_station.py t2)
  local rc
  echo "== T2 on both stations"
  python3 -I "$REPO/tools/fresh_station.py" t2
  rc=$?
  echo "T2 on both stations: exit $rc; log $(ls -1t "$REPO"/local/fresh/both-*Z.log 2>/dev/null | head -n 1)"
  t2_result "$rc" "both stations"
}

# ---- choice 6 holds WWV blocks off (Alex, 2026-12-09, landing order item 9: WWV is on at both stations) ----
# --fresh turns WWV on and skips only its opening block, so a block (up to 25 min) can start mid-run and leave the
# scanner reading state wwv, deaf to the ALE leg's call. After each --fresh passes (its PASS line has read the clock),
# choice 6 holds that station's WWV blocks off with the scanner's own off switch, local/scan/wwv-off (tools/wwv_hold.py:
# the launcher gives ale-scan --no-wwv on every start, so a step that restarts the scanner keeps the hold). The run's end
# gives WWV back and restarts the scanner past its opening block, pass or fail, from one path (wwv_release_all: the
# run's last step, or the trap on EXIT, INT, TERM and HUP). Every line goes to the run's log.
WWV_HOLD_STEP="WWV blocks held off on both stations after --fresh, given back at the end"
WWV_HOLD=      # the step's outcome for the steps list
WWV_HELD=      # the stations this run holds, until released
WWV_FAILED=    # set when a hold or a release did not pass
WWV_TRIED=     # set when a hold was attempted: the steps list says "no hold attempted" otherwise

wwv_on_station() {  # hold|release STATION: tools/wwv_hold.py in the station's own checkout, one line out
  on "$2" "cd ~/greybeard-ale && python3 -I tools/wwv_hold.py $1"
}

wwv_hold() {  # STATION: 0 when the hold is on and the scanner reads scan
  local out rc
  WWV_TRIED=1
  # A later --fresh clears the switch, so hold again but release each station only once, even on a partial write.
  case " $WWV_HELD " in
    *" $1 "*) [ "${2:-}" = if-needed ] && return 0 ;;
    *) WWV_HELD="${WWV_HELD:+$WWV_HELD }$1" ;;
  esac
  out=$(wwv_on_station hold "$1"); rc=$?
  echo "WWV hold $1: ${out:-the station did not answer} (exit $rc)"
  [ $rc = 0 ] || WWV_FAILED=1
  return $rc
}

wwv_release_all() {  # once per run: 0 when every held station says WWV is back on
  [ -n "$WWV_HELD" ] || return 0
  local st out rc=0 one held=$WWV_HELD d
  local -a pids=()
  WWV_HELD=
  echo "== WWV blocks back on, $held (the run's end)"
  # each station's release restarts its own scanner and keys nothing: both at once (choice 6 finding 7), the lines
  # in station order
  d=$(mktemp -d "$LOGDIR/.wwv-release.XXXXXX") || d=
  for st in $held; do
    if [ -n "$d" ]; then
      ( out=$(wwv_on_station release "$st"); echo $? > "$d/$st.rc"; printf '%s' "$out" > "$d/$st.out" ) &
      pids+=($!)
    fi
  done
  [ ${#pids[@]} -gt 0 ] && wait "${pids[@]}"   # these releases only: never another job of the menu
  for st in $held; do
    if [ -n "$d" ] && [ -s "$d/$st.rc" ]; then
      one=$(cat "$d/$st.rc"); out=$(cat "$d/$st.out")
    else
      out=$(wwv_on_station release "$st"); one=$?
    fi
    echo "WWV release $st: ${out:-the station did not answer} (exit $one)"
    [ "$one" = 0 ] || { rc=1; echo "WWV MAY STILL BE HELD OFF at $st: run tools/wwv_hold.py release in ~/greybeard-ale there, or --fresh"; }
  done
  [ -n "$d" ] && /bin/rm -rf -- "$d"
  [ $rc = 0 ] || WWV_FAILED=1
  return $rc
}

# ---- choice 6: legs stand alone (finding 5, Alex 2026-12-10; ROADMAP "Landing order": a harness bug has its step
# marked known broken and logged, and the run goes on) ----
# Keep the verdict separate from permission to start the next step. The caller owns run_rc.
record_result() {
  case $1 in
    0) ;;
    2) [ "$run_rc" != 0 ] || run_rc=2 ;;
    5) [ "$run_rc" = 1 ] || run_rc=5 ;;
    *) run_rc=1 ;;
  esac
}
HARNESS_STEPS=()   # the steps marked known broken this run
STATION_READ_STEP="The stations read before the run (tools/station_read.py; read only)"
STATION_READ=
c_station_read() {  # the T2 read of both stations, into the log (choice 6 finding 6)
  local rc
  echo "== the stations, read before the run (tools/station_read.py)"
  python3 -I "$REPO/tools/station_read.py"; rc=$?
  STATION_READ="exit $rc"
  return $rc
}
go_on() {  # RC STEP [OUTCOME]: 0 when the run goes on after STEP's exit RC; else the code to stop with
  local rc=$1 step=$2 head reason
  record_result "$rc"
  case $rc in
    0) return 0 ;;
    2) # Only a step that said NOT RUN before it changed anything, or this read-only address refusal, can proceed to
       # the usual station check.
       if [[ ${3:-} == *"NOT RUN: "* ]]; then
         reason="step not run"
       else
         [[ $step = follow-on || $step = "$FOLLOW_ON_STEP" ]] &&
           [[ ${3:-} = "refused (exit 2): REFUSED: follow-on: no service address fits AQC-ALE ("* ]] || return 2
         reason="address refusal"
       fi ;;
    5) HARNESS_STEPS+=("$step")
       reason="harness fault"
       echo "== harness fault: $step: marked known broken and logged; are the stations as the run left them?" ;;
    *) reason="failure"
       echo "== FAIL: $step (exit $rc)" ;;
  esac
  head=${GALE_DEPLOY_COMMIT:-$(git -C "$REPO" rev-parse HEAD)}
  if python3 -I "$REPO/tools/station_read.py" --in-run --head "$head"; then
    echo "the run goes on past the $reason in: $step"
    return 0
  fi
  echo "stopped: after the $reason in $step the stations are not in a known state"
  return "$rc"
}

# c_update_t3: choice 6. The stations are updated before every round trip, from this checkout: --fresh
# Gangleri, then --fresh Har (each deploys and confirms DUMMY LOAD, grants no ALE ANSWER in EMCON, and its T2 checks that
# station alone), then T2 on both stations, then T3, then the ALE leg, then stage 5's station step (the station runs
# itself), then stage 5's EMCON step (EMCON revokes every grant), then stage 6's RLSU step, then the station voice step (Alex, 2026-12-04: "Run 5 and 6 first").
# Independent legs continue after a red if the stations still pass the in-run read.
# EMCON, ALE answers and the standing grants go off on
# both stations at the end whatever happened. It asks nothing. The last lines list each step and its exit.
T0_T1_STEP="T0 and T1, before any station is touched (ROADMAP 4.1 rule 9)"
T0_T1=         # the step's outcome for the steps list
RUN_UNPROVEN=  # set when a step of choice 6 or the matrix is not run or not proven: the run's exit is not 0
RUN_T0=        # the epoch second choice 6 began touching stations: the word label step reads rows since then
# GALE_GATE_SUMMARY_DIR can point to a gate's parent directory containing T0/last.json and T1/last.json.
station_lock() {
  take_station_lock || return $?
  if [[ -n ${GALE_MENU_SOCKET:-} ]]; then
    python3 -I "$REPO/tools/leg_stop.py" share-lock || return 2
  fi
}

take_station_lock() {  # hold the station lock for the rest of this run (Alex, 2026-12-11: station legs take only the
  # station lock, never the test slot; a bench run never holds up air time). Reused when the caller already holds it.
  python3 -I "$REPO/tools/test_slot.py" station-held && return 0
  local lock=${GALE_STATION_LOCK:-$HOME/t9-station.lock}
  { exec 8>>"$lock"; } 2>/dev/null || { echo "REFUSED: menu: station lock unavailable: check GALE_STATION_LOCK"; return 2; }
  if ! flock -n 8; then
    local start=$SECONDS
    while :; do
      echo "waiting for the station lock $lock ($((SECONDS - start))s elapsed)"
      flock -E 75 -w 60 8 && break
      if [ $? != 75 ] || (( SECONDS - start >= 28800 )); then
        echo "REFUSED: menu: could not acquire the station lock: retry after the current run"; return 2
      fi
    done
  fi
  export GALE_STATION_LOCK_FD=8
}

c_t0_t1() {  # reuse proven tiers on this checkout or run them, stopping at the first nonzero exit
  local t rc
  if [ -n "${T6_NO_T0_T1:-}" ]; then  # T6_NO_T0_T1=1: the station part only (Alex, 2026-12-11: "just run the t6 part not t0 and t1")
    T0_T1="not run (T6_NO_T0_T1)"
    RUN_UNPROVEN=1
    echo "== T0 and T1 not run (T6_NO_T0_T1): the station part only"
    return 0
  fi
  for t in t0 t1; do
    if python3 -I "$REPO/tools/test_slot.py" reuse "$REPO" "${t^^}"; then
      continue
    fi
    if [[ -f "$REPO/tools/suite_release.py" ]]; then   # the suite: both tiers here, on the core beside this checkout
      echo "== $t on this computer"
      python3 -IB "$REPO/tools/harness.py" run "$t" --no-table --no-reuse --slot choice6
    elif [ "$t" = t0 ]; then
      echo "== t0 on saga"
      env -u GALE_MENU_RUN -u GALE_MODE_LABEL -u GALE_MODE_KEYS python3 -I "$REPO/tools/agent_walk.py" t0 --slot gate
    else
      echo "== t1 remote with local station tables"
      python3 -I "$REPO/tools/harness.py" run t1 --remote --slot choice6
    fi
    rc=$?
    if [ $rc != 0 ]; then
      T0_T1="$t exit $rc"
      echo "stopped: $t exit $rc; no station was touched"
      return $rc
    fi
  done
  T0_T1="t0 exit 0, t1 exit 0"
  return 0
}

# tools/prekey_check.py (#228): a seconds-long check of both stations before choice 6 sets up or keys anything: each
# core answers on its line API, accepts its installed service tables (--check-services) and passes the T2 preflight.
# Read only. A station that fails stops the run before scan cleanup or any setup, naming the station and the check.
PREKEY_STEP="Both stations checked before any setup: line API, service tables, T2 preflight (read only)"
PREKEY=         # the step's outcome for the steps list
c_prekey() {
  local rc
  echo "== both stations checked before any setup (tools/prekey_check.py; read only)"
  python3 -I "$REPO/tools/prekey_check.py" "$@"; rc=$?
  PREKEY="exit $rc"
  return $rc
}

c_t6_preflight() {
  local eng bz
  detect_layout || return 2
  # Recheck mutable state under the lock after the bench tiers.
  c_t0_t1 || return $?
  station_lock || return $?   # after T0 and T1: saga's bench tiers never hold the stations
  view_start
  RUN_T0=$(date +%s)
  if [ "${1:-}" = mode-matrix ] && [ "${T6_MATRIX_NO_SETUP:-}" = 1 ]; then
    # With no deploy to follow, verify HEAD and manifests again under the lock.
    python3 -I "$REPO/tools/station_read.py" --ready mode-matrix --prekey
    return $?
  fi
  if ! eng=$(eng_marker); then   # before anything: no deploy, no key while the engineering kiosk holds a station
    echo "refused: $eng; nothing was run"
    return 2
  fi
  # #203 item 6: a station running the round trip is not touched: the cleanup below changes a station, so ask first
  if ! bz=$(busy); then
    echo "refused: ${bz:-a station cannot be asked}; nothing was changed"
    return 2
  fi
  # #228: a station that is broken stops the run here, before scan cleanup or any setup
  c_prekey || { echo "stopped: a station failed the pre-key check; nothing was changed"; return 2; }
}

c_t6_setup() {  # shared by choice 6 and the matrix; writes setup outcomes into the caller's got array
  local st rc=0 n=0
  c_station_read || { echo "REFUSED: station setup: state changed: check station_read.py and retry"; return 2; }
  ale_trap   # later steps grant ALE answers: from here, they go off however the run ends
  c_scan_cleanup; rc=$?   # first: a test service an earlier run's scan step left installed is taken out
  if [ "$rc" = 0 ]; then
    for st in gangleri har; do
      chain_fresh "$st"; rc=$?
      got[$n]="exit $rc"
      n=$((n + 1))
      if [ "$rc" = 0 ]; then wwv_hold "$st"; rc=$?; fi
      if [ "$rc" != 0 ]; then
        [ "${1:-}" = choice6 ] || return "$rc"   # matrix setup still stops here
        record_result "$rc"
      fi
    done
    if [ "${1:-}" = choice6 ]; then rc=$run_rc; fi
  fi
  if [ "$rc" = 0 ] && [ -n "$INSTALLED" ]; then   # the run's summary says what the fresh setups left
    INSTALL_REASONS=$(python3 -I "$REPO/tools/station_read.py" --layout | tail -n +2)
  fi
  if [ "$rc" = 0 ]; then
    c_t2_both; rc=$?
    got[2]="exit $rc"
  fi
  if [ "$rc" = 0 ]; then   # the radio front end, set by BC on both stations before anything keys (c_frontend)
    c_frontend; rc=$?
  fi
  if [ "$rc" = 0 ]; then   # the fresh setups restarted both cores: each is in EMCON until this releases it
    emcon_ready; rc=$?
    [ "$rc" = 0 ] || got[3]="not run: EMCON after the restart: $EMCON_START"
  fi
  if [ "$rc" = 0 ]; then
    c_t3; rc=$?
    got[3]="exit $rc"
    if [ "${1:-}" = choice6 ]; then go_on "$rc" "${label[3]}"; rc=$?; fi
  fi
  return "$rc"
}

t6_mode_lists() {  # local precheck before any station work, or the two lists for the matrix
  python3 -I - "$REPO" "$1" "${T6_PAYLOAD_MODES:-}" "${T6_ARQ_MODE:-}" <<'PYCODE'
import os
import sys
from pathlib import Path

repo, action, selected, arq = sys.argv[1:]
sys.path.insert(0, str(Path(repo) / "tools"))
from appa_tx import MODES
from services import ServiceError, step0_plan

try:
    table = step0_plan(Path(repo) / "plans/services")
except ServiceError as e:
    print(f"refused: {e}", file=sys.stderr)
    sys.exit(2)
payload = table["radio"].get("payload_modes", [])


def matrix_modes(name, available):
    value = os.environ.get(name)
    if not value:
        return list(available)
    return [] if value == "none" else value.split(",")


if action == "list":
    payload_modes = matrix_modes("T6_MATRIX_PAYLOAD", payload)
    arq_modes = matrix_modes("T6_MATRIX_ARQ", MODES)
else:
    payload_modes = selected.split(",") if selected else []
    arq_modes = [arq] if arq else []

errors = sys.stderr if action == "list" else sys.stdout
for mode in payload_modes:
    if mode not in payload:
        print(f"refused: the {table['service']} table does not list payload mode {mode or '(empty)'}", file=errors)
        sys.exit(2)
for mode in arq_modes:
    if mode not in MODES:
        print(f"refused: ARQ mode must be one of {', '.join(MODES)}", file=errors)
        sys.exit(2)
if action == "list":
    print(" ".join(payload_modes), " ".join(arq_modes), sep="|")
PYCODE
}

c_update_t3() {
  local rc=0 i run_rc=0
  local -a label=("--fresh gangleri (deploy, T2 on gangleri)" "--fresh har (deploy, T2 on har)"
                  "T2 on both stations" "T3 round trip" "Live reply windows and SIS delivery both ways"
                  "$STANDING_STEP" "$EMCON_STEP" "$RLSU_STEP" "$FOLLOW_ON_STEP" "$VOICE_STEP" "$EMCON_OFF_STEP"
                  "ALE answers off on both stations" "$GRANTS_STEP")
  local -a got=("not run" "not run" "not run" "not run" "not run" "not run" "not run" "not run" "not run" "not run"
                "not run" "not run" "not run")
  local -a arq_args=()
  [ -z "${T6_ARQ_MODE:-}" ] || arq_args=(--arq-mode "$T6_ARQ_MODE")
  c_t6_preflight || return $?
  echo "SKIP: $FIRST_SEND_NOTE"
  c_t6_setup choice6; rc=$?
  local ale_ok=
  if [ $rc = 0 ]; then
    c_ale_leg --reply-windows --sis-delivery "${arq_args[@]}"; rc=$?
    got[4]=$ALE_LEG
    [ $rc = 0 ] && ale_ok=1
    go_on $rc "${label[4]}"; rc=$?
  fi
  if [ $rc = 0 ]; then
    c_standing; rc=$?
    got[5]=$STANDING
    go_on $rc "${label[5]}"; rc=$?
  fi
  if [ $rc = 0 ]; then
    c_emcon; rc=$?
    got[6]=$EMCON
    go_on $rc "${label[6]}"; rc=$?
  fi
  if [ $rc = 0 ]; then
    c_rlsu; rc=$?
    got[7]=$RLSU
    go_on $rc "${label[7]}" "$RLSU"; rc=$?
  fi
  if [ $rc = 0 ]; then
    c_follow_on; rc=$?
    got[8]=$FOLLOW_ON
    go_on $rc "${label[8]}" "$FOLLOW_ON"; rc=$?
  fi
  if [ $rc = 0 ]; then
    c_voice; rc=$?
    got[9]=$VOICE
    go_on $rc "${label[9]}"; rc=$?
  fi
  if [ $rc = 0 ]; then   # the unattended steps (c_scan_services to c_payload_modes), listed after the off steps below
    c_scan_services; rc=$?
    go_on $rc "$SCAN_SERVICES_STEP"; rc=$?
  fi
  if [ $rc = 0 ]; then   # it reads the rows of this run's ALE call: not run when the ALE leg did not pass
    if [ -n "$ale_ok" ]; then
      c_word_label; rc=$?
      go_on $rc "$WORD_LABEL_STEP"; rc=$?
    else
      WORD_LABEL="not run: it reads this run's ALE call, and the ALE leg did not pass"
    fi
  fi
  if [ $rc = 0 ]; then
    c_payload_modes; rc=$?
    go_on $rc "$PAYLOAD_MODES_STEP"; rc=$?
  fi
  if [ $rc = 0 ]; then
    c_tx_read; rc=$?
    go_on $rc "$TX_READ_STEP"; rc=$?
  fi
  local collective="not run"
  if [ $rc = 0 ]; then
    c_ale_leg --collective; rc=$?
    collective=$ALE_LEG
    go_on $rc "Group, AnyCall and AllCall" "$collective"; rc=$?
  fi
  if [ $rc = 0 ]; then   # the transmit-path steps (c_key_order, c_air_steps), listed after the off steps below
    c_key_order; rc=$?
    go_on $rc "$KEY_ORDER_STEP"; rc=$?
  fi
  if [ $rc = 0 ]; then
    c_air_steps; rc=$?
    go_on $rc "$AIR_STEPS_STEP"; rc=$?
  fi
  if [ $rc = 0 ]; then   # LQA polling across the scan channels, and the call on the channel its LQA ranks best (c_lqa_poll)
    c_lqa_poll; rc=$?
    go_on $rc "$LQA_POLL_STEP"; rc=$?
  fi
  if [ $rc = 0 ]; then   # LQA by service, last: it brings in a test service and keys one ALE call (c_lqa_service)
    if [ -n "$ale_ok" ]; then   # it reads the run's service heard by this run's ALE leg
      c_lqa_service; rc=$?
      go_on $rc "$LQA_SERVICE_STEP"; rc=$?
    else
      LQA_SERVICE="not run: it reads this run's ALE call, and the ALE leg did not pass"
    fi
  fi
  record_result "$rc"
  [ -z "$RUN_UNPROVEN" ] || record_result 2
  rc=$run_rc
  ale_off_all || rc=1
  wwv_release_all || rc=1
  ale_untrap
  got[10]=$EMCON_OFF
  got[11]=$ALE_OFF
  got[12]=$GRANTS_OFF
  if [ -n "$WWV_FAILED" ]; then WWV_HOLD="exit 1"
  elif [ -n "$WWV_TRIED" ]; then WWV_HOLD="exit 0"
  else WWV_HOLD="no hold attempted"; fi
  lq_list   # before the steps list: the list ends on the last step, as it always has
  echo "== harness faults (known broken, logged; the run goes on where the stations read as it left them)"
  if [ ${#HARNESS_STEPS[@]} -gt 0 ]; then printf '%s\n' "${HARNESS_STEPS[@]}"; else echo "none"; fi
  echo "== steps"
  for i in "${!label[@]}"; do echo "${label[$i]}: ${got[$i]}"; done
  echo "$T0_T1_STEP: $T0_T1"
  [ -z "$INSTALLED" ] || { echo "== stations installed by scripts/install.sh"; echo "$INSTALL_REASONS"; }
  echo "$STATION_READ_STEP: ${STATION_READ:-not run}"
  echo "$WWV_HOLD_STEP: $WWV_HOLD"
  echo "$SCAN_CLEANUP_STEP: ${SCAN_CLEANUP:-not run}"
  echo "$FRONTEND_STEP: ${FRONTEND:-not run}"
  echo "$SCAN_SERVICES_STEP: ${SCAN_SERVICES:-not run}"
  echo "$WORD_LABEL_STEP: ${WORD_LABEL:-not run}"
  echo "$PAYLOAD_MODES_STEP: ${PAYLOAD_MODES:-not run}"
  echo "$TX_READ_STEP: ${TX_READ:-not run}"
  echo "Group, AnyCall and AllCall: $collective"
  echo "$KEY_ORDER_STEP: ${KEY_ORDER:-not run}"
  echo "$AIR_STEPS_STEP: ${AIR_STEPS:-not run}"
  echo "$LQA_POLL_STEP: ${LQA_POLL:-not run}"
  echo "$LQA_SERVICE_STEP: ${LQA_SERVICE:-not run}"
  return $rc
}

c_mode_matrix() (  # same lock as the station runs, held through cleanup
  local rc=0 step_rc mode out lists src dst label verdict direction
  local -a got=() payload arq matrix=()
  lists=$MATRIX_LISTS
  read -r -a payload <<<"${lists%%|*}"
  read -r -a arq <<<"${lists#*|}"
  c_t6_preflight mode-matrix || return $?
  echo "SKIP: $FIRST_SEND_NOTE"
  if [ "${T6_MATRIX_NO_SETUP:-}" = 1 ]; then
    echo "== mode-matrix: T6_MATRIX_NO_SETUP=1: both deployments match HEAD and manifests, skipping scan cleanup, --fresh, T2, front end and T3"
    ale_trap
    local st
    for st in gangleri har; do
      wwv_hold "$st" || { rc=$?; break; }
    done
    if [ "$rc" = 0 ]; then emcon_ready; rc=$?; fi
  else
    c_t6_setup; rc=$?
  fi
  if [ "$rc" = 0 ]; then
    for label in Payload ARQ; do
      local -a modes=("${payload[@]}")
      [ "$label" != ARQ ] || modes=("${arq[@]}")
      for mode in "${modes[@]}"; do
        if [ "$label" = Payload ]; then
          out=$(T6_PAYLOAD_MODES="$mode" c_payload_modes --matrix-start "$RUN_T0"); step_rc=$?
          src=gangleri dst=har
          if [ "$step_rc" = 2 ]; then
            printf '%s\n' "$out"
            [ "$rc" != 0 ] || rc=2
            break  # no payload verdict for an unattempted direction
          fi
        else
          out=$(c_ale_leg --arq-only --reply-windows --arq-mode "$mode"); step_rc=$?
          src=$ALE_CALLER dst=$ALE_CALLED
        fi
        printf '%s\n' "$out" | sed "/^$label $mode .*: /d"
        for direction in "$src to $dst" "$dst to $src"; do
          if [[ -n ${picked_directions:-} && " $picked_directions " != *" $label:$mode:${direction%% *} "* ]]; then
            continue
          fi
          verdict=$(printf '%s\n' "$out" | grep -m1 -F "$label $mode $direction: ")
          matrix+=("${verdict:-$label $mode $direction: FAIL}")
        done
        [ "$rc" != 0 ] || rc=$step_rc
      done
    done
  fi
  [ -z "$RUN_UNPROVEN" ] || [ "$rc" != 0 ] || rc=2
  ale_off_all || { [ "$rc" != 0 ] || rc=1; }
  wwv_release_all || { [ "$rc" != 0 ] || rc=1; }
  ale_untrap
  if [ "${#matrix[@]}" -gt 0 ]; then
    echo "== Payload and 5066 mode matrix"
    printf '%s\n' "${matrix[@]}"
  fi
  return "$rc"
)


# ---- Stage 7's station voice step (choice 6, after the ALE leg and the stage 5 and 6 steps) ----
# Alex, 2026-12-03: Stage 7's station voice test is a scripted step of choice 6, "But i provide the voice files, me
# recording myself identifying". tools/voice_leg.py sends the newest WAV in ~/.local/share/greybeard-ale/testdata/voice
# on saga (the source clip, never named) both ways, for each voice profile the service table enables, walked on both
# kiosks into the dummy loads (docs/gale-voice.md, "The station voice step"). Its exit 2 (no source clip, or another
# refusal before anything went on the air) is reported as refused, not failed; the run's exit is still 2.
VOICE_STEP="Stage 7 voice both directions (Codec2 700C and MELPe, the source clip)"
VOICE=   # the step's outcome for the steps list: "exit N", or "refused (exit 2): <why>"

c_voice() {
  local b dl rc out why
  b=$(busy) || { echo "refused: ${b:-a station cannot be asked}"; VOICE="refused (exit 2): a station is busy or cannot be asked"; return 2; }
  dl=$(har_dummy)
  case $dl in
    ""|none) echo "refused: Har's DUMMY LOAD is not confirmed or cannot be read"
             VOICE="refused (exit 2): Har's DUMMY LOAD is not confirmed or cannot be read"; return 2 ;;
  esac
  out=$(python3 -I "$REPO/tools/voice_leg.py"); rc=$?
  echo "$out"
  lq_collect "$out"
  if [ $rc = 2 ]; then
    why=$(printf '%s\n' "$out" | grep -m1 '^refused: ' | sed 's/^refused: //')
    VOICE="refused (exit 2)${why:+: $why}"
  else
    VOICE="exit $rc"
  fi
  return $rc
}

# ---- Stage 5's station step and stage 6's RLSU step (choice 6, after the ALE leg, before the voice step) ----
# Alex, 2026-12-03: stages 5 and 6 are scripted steps of choice 6 ("Script both"), in the pattern of the voice step.
# tools/standing_leg.py: each station in turn sends from its kiosk, and the far station receipts it with no operator
# act under the machine mode and auto-QSL grants its kiosk gave in BBS-SETUP; the grants and settings are put back and
# read back (docs/test-procedure.md, "Choice 6: the station runs itself"). tools/rlsu_leg.py: both stations switched to
# fixed-channel RLSU with values derived from the bare files and this run's measurements, a BOOK call and an ARQ
# message both ways, then ALE answers off and both stations back on 2G, byte for byte (docs/ale3g.md, "The choice 6
# RLSU step"). Exit 2 from either (a value or a table that cannot be read, before anything changed) is reported as
# refused, with its reason; the run's exit is still 2.
STANDING_STEP="Stage 5 the station runs itself, both directions (machine mode and auto-QSL)"
RLSU_STEP="Stage 6 RLSU and 5066 ARQ, both directions"
STANDING=   # each step's outcome for the steps list: "exit N", or "refused (exit 2): <why>"
RLSU=
FOLLOW_ON_STEP="ALE follow-on data channel, both directions"
FOLLOW_ON=

# leg_step VAR SCRIPT: one leg, after the busy and DUMMY LOAD checks c_voice makes; VAR gets its outcome as above.
leg_step() {
  local var=$1 script=$2 b dl rc out why
  shift 2   # the rest are the leg's own arguments
  b=$(busy) || { echo "refused: ${b:-a station cannot be asked}"
                 printf -v "$var" '%s' "refused (exit 2): a station is busy or cannot be asked"; return 2; }
  dl=$(har_dummy)
  case $dl in
    ""|none) echo "refused: Har's DUMMY LOAD is not confirmed or cannot be read"
             printf -v "$var" '%s' "refused (exit 2): Har's DUMMY LOAD is not confirmed or cannot be read"; return 2 ;;
  esac
  out=$(python3 -I "$REPO/tools/$script" "$@"); rc=$?
  echo "$out"
  lq_collect "$out"
  if [ $rc = 2 ]; then
    why=$(printf '%s\n' "$out" | grep -Em1 '^(refused|REFUSED): ' | sed 's/^refused: //')
    printf -v "$var" '%s' "refused (exit 2)${why:+: $why}"
  elif [ $rc = 5 ]; then
    printf -v "$var" '%s' "$(harness_line "$out")"
  else
    printf -v "$var" '%s' "exit $rc"
  fi
  if [ "$var" = PAYLOAD_MODES ]; then
    local verdicts
    verdicts=$(printf '%s\n' "$out" | grep -E '^Payload [^ ]+ (gangleri to har|har to gangleri): (PASS|FAIL|LINK QUALITY \(#190\))$')
    if [ -n "$verdicts" ]; then PAYLOAD_MODES+=$'\n'"$verdicts"; fi
  fi
  return $rc
}

harness_line() {  # TEXT: a step's outcome for the steps list when it exits 5, with its first HARNESS FAULT line
  local why
  why=$(printf '%s\n' "$1" | grep -m1 '^HARNESS FAULT ' | sed 's/^HARNESS FAULT //')
  echo "harness fault (exit 5), known broken, logged${why:+: $why}"
}

c_standing() { leg_step STANDING standing_leg.py; }

c_rlsu() { leg_step RLSU rlsu_leg.py; }
c_follow_on() { leg_step FOLLOW_ON follow_on_leg.py; }

# ---- Stage 5's EMCON step (choice 6, after stage 5's station step, before the RLSU step) ----
# Alex, 2026-12-04 (ROADMAP stage 5's done-when): "EMCON on revokes every grant, checked by a step of choice 6 that is
# proved on T1 first" (tools/agent_walk.py t1 --emcon). tools/emcon_leg.py, on each station in turn: the standing
# grants its table allows given on its kiosk with their own y (machine mode, auto-QSL, routing where its controller
# grants it, ALE answers), SETTINGS e and y turns radio silence on, and every grant must be gone in the core, at the
# station controller and at gale-key, and on screen; e and y again turns it off, and no grant comes back; then
# everything is put back and read back (docs/test-procedure.md, "Choice 6: EMCON revokes every grant"). It gives its
# own grants, because stage 5's step puts its grants back off; it runs before the RLSU step, which grants ALE answers
# again itself. Nothing keys: it grants only on an idle station, before any send. EMCON goes off on both
# stations at the run's end, pass or fail (emcon_off, in ale_off_all).
EMCON_STEP="Stage 5 EMCON revokes every grant, both stations (SETTINGS e)"
EMCON=   # the step's outcome for the steps list

c_emcon() { leg_step EMCON emcon_leg.py; }

# ---- choice 6's transmit-path steps (after the voice step) ----
# tools/key_order_leg.py: on each station with gale-key, a key order and a prepare from a process outside the station
# controller's unit (the ssh session's own) must be refused as not the controller's, and gale-key must read not keyed,
# its PTT lines low and its last key timestamp unchanged; it keys nothing (ROADMAP stage 2: "gale-key refusing an order
# that did not come from the controller"). tools/air_steps_leg.py: on each station where they apply, the bench key and
# the PTT line as e12 makes them, then the first on-air step (refused again and nothing keyed where it is recorded,
# walked where it is not), in the station's Step 0 service, each key 5 s into the dummy load; a radio head is not run
# (docs/test-procedure.md, "Choice 6: gale-key takes orders from the controller only" and "Choice 6: the bench key
# and the first on-air step").
KEY_ORDER_STEP="gale-key refuses an order not from the station controller, both stations (keys nothing)"
AIR_STEPS_STEP="Bench key, PTT line and first on-air step into the dummy load (Step 0 service)"
KEY_ORDER=   # each step's outcome for the steps list
AIR_STEPS=

c_key_order() { leg_step KEY_ORDER key_order_leg.py; }

c_air_steps() { leg_step AIR_STEPS air_steps_leg.py; }

# ---- choice 6's unattended steps (after the voice step, before the transmit-path steps) ----
# Alex, 2026-12-07: fill the test gaps, the unattended legs and the features with unit tests only.
# tools/scan_services_leg.py: on each station with a scanner, a service turned off from the kiosk leaves the scan the
# scanner reports and turned on again rejoins it, on the plan it ran; the station ends as it began; nothing keys.
# tools/word_label_leg.py: on each station, the
# ALE word rows received this run carry their channel's label; read only. tools/payload_modes_leg.py: each payload
# mode of the Step 0 service's table, one short plain message each way, keyed into the dummy loads, decoded and content
# checked on the far station's RX-LOG (docs/test-procedure.md, "Choice 6: services leave and rejoin the scan" to
# "Choice 6: payload modes on the air").
# tools/tx_read_leg.py (issue #88): on each station whose radio is an FT-857 or FT-897 on the controller's CAT port,
# gale-rx's tx_read reads opcodes 10, F7 and BD on receive, read only, and the replies hold their documented form
# (docs/test-procedure.md, "Choice 6: the radio's TX state and meters on receive"); nothing keys.
# tools/lqa_service_leg.py runs last, after the transmit-path steps (Tyr, 2026-12-08: the other new steps get their run
# even when it fails): through each station's core, LQA is kept and reported per service, and the far station's call is
# heard in the run's service and no other. A station that works one service gets a receive-only test service on some
# of its own channel table's dials for the step, and the far station keys one ALE call in the run's service, into the
# dummy loads, while both are scanned; the station ends as it began (docs/test-procedure.md, "Choice 6: LQA by
# service").
SCAN_SERVICES_STEP="Services leave and rejoin the scan, each station with a scanner (keys nothing)"
LQA_SERVICE_STEP="LQA kept and reported per service, a test service beside the run's (last; one ALE call in the run's service, into the dummy loads)"
WORD_LABEL_STEP="Received ALE word rows carry their channel's label, both stations (read only)"
PAYLOAD_MODES_STEP="Payload modes both directions, decoded and content checked (Step 0 service, into the dummy loads)"
SCAN_SERVICES=   # each step's outcome for the steps list
LQA_SERVICE=
WORD_LABEL=
PAYLOAD_MODES=
TX_READ_STEP="The radio's TX state and meters read on receive through gale-rx (opcodes 10, F7, BD; read only)"
TX_READ=

c_scan_services() { leg_step SCAN_SERVICES scan_services_leg.py; }

# The scan step brings in a test service on a station that works one (tools/scan_services_leg.py, step 0 and 6). A run
# killed past its restore leaves it installed, with the step's folder on the station as its marker: choice 6 takes it
# out first, before the deploys, with the step's own remove and read-back (--cleanup). Nothing keys; with nothing left
# it only reads. A failure stops the run there.
SCAN_CLEANUP_STEP="Test service left by an earlier scan step taken out, each station (first; keys nothing)"
SCAN_CLEANUP=   # the step's outcome for the steps list

# ---- choice 6's front-end step (after T2 on both stations, before T3: nothing keys before it) ----
# Alex, 2026-12-03 (#116): "Read, and set by BC". tools/frontend_leg.py: on each station, gale-rx reads the radio's
# EEPROM, writes with BC only the front-end pairs that differ (IPO, ATT, NB and AGC on; the neighbour byte kept; BE
# refused in every form) and reads each written pair again; it keys and tunes nothing. A read that fails is a refusal
# (exit 2); a pair that still differs after its write is a failure (docs/test-procedure.md, "Choice 6: the radio front
# end").
FRONTEND_STEP="Radio front end read, set by BC and read again, both stations (keys nothing)"
FRONTEND=   # the step's outcome for the steps list

# It keys nothing, so it asks nothing about Har's DUMMY LOAD (leg_step does).
c_frontend() {
  local rc out why
  out=$(python3 -I "$REPO/tools/frontend_leg.py"); rc=$?
  echo "$out"
  if [ $rc = 2 ]; then
    why=$(printf '%s\n' "$out" | grep -m1 '^refused: ' | sed 's/^refused: //')
    FRONTEND="refused (exit 2)${why:+: $why}"
  else
    FRONTEND="exit $rc"
  fi
  t2_result "$rc" "front end on both stations"
}

c_scan_cleanup() {
  local rc out
  out=$(python3 -I "$REPO/tools/scan_services_leg.py" --cleanup); rc=$?
  echo "$out"
  SCAN_CLEANUP="exit $rc"
  return $rc
}

c_lqa_service() { leg_step LQA_SERVICE lqa_service_leg.py; }

# tools/ale_leg.py --lqa (#147; MIL-STD-188-141B A.5.6.3.4 and A.5.4.5): the same step T1 runs on its stand (tools/agent_walk.py
# run_lqa_case), on the stations. Gangleri's kiosk polls Har on a channel of its scan plan (BOOK l, the poll row, y), reads
# the measurement BOOK shows both ways (rx and tx BER and SINAD) against each controller's stored LQA, then calls on the
# channel its LQA ranks best and reads the call's rx=/tx= values. LQA polling is opt-in, so the step puts the two lines in
# each station's gale-rx.conf when its core does not advertise them, and takes them out at its end. Into the dummy loads.
LQA_POLL_STEP="LQA polling across the scan channels, and the call on the channel its LQA ranks best (rx=/tx= read; into the dummy loads)"
LQA_POLL=

c_lqa_poll() {  # exit 4 from the leg (no ALE link control there) is "not run": the run goes on and cannot pass
  local b dl rc out
  b=$(busy) || { echo "refused: ${b:-a station cannot be asked}"; LQA_POLL="refused (exit 2): a station is busy or cannot be asked"; return 2; }
  dl=$(har_dummy)
  case $dl in
    ""|none) echo "refused: Har's DUMMY LOAD is not confirmed or cannot be read"
             LQA_POLL="refused (exit 2): Har's DUMMY LOAD is not confirmed or cannot be read"; return 2 ;;
  esac
  out=$(python3 -I "$REPO/tools/ale_leg.py" --lqa --caller "$ALE_CALLER" --called "$ALE_CALLED"); rc=$?
  echo "$out"
  lq_collect "$out"
  if [ $rc = 4 ]; then
    LQA_POLL=$(printf '%s\n' "$out" | grep -m1 '^not run: ' || echo "not run")
    RUN_UNPROVEN=1
    return 0
  fi
  if [ $rc = 5 ]; then LQA_POLL=$(harness_line "$out"); return 5; fi
  LQA_POLL="exit $rc"
  return $rc
}

# only the rows of this run: its age in seconds (the run's first touch of a station to now)
c_word_label() { leg_step WORD_LABEL word_label_leg.py --since "$(( $(date +%s) - ${RUN_T0:-$(date +%s)} ))"; }

c_payload_modes() {
  local -a args=()
  [ -z "${T6_PAYLOAD_MODES:-}" ] || args=(--modes "$T6_PAYLOAD_MODES")
  leg_step PAYLOAD_MODES payload_modes_leg.py "${args[@]}" "$@"
}

c_tx_read() { leg_step TX_READ tx_read_leg.py; }

c_show_t3() {
  on gangleri "cat $STATE/last.txt" || { echo "no last.txt on gangleri"; return 1; }
  echo "summary: gangleri:$STATE/last.txt"
}

c_tail_fresh() {
  local st=${1:-} f
  if [ -z "$st" ]; then
    read -r -p "station (gangleri or har): " st
  fi
  case $st in gangleri|g) st=gangleri ;; har|h) st=har ;; *) echo "no station $st"; return 2 ;; esac
  f=$(last_fresh_log "$st")
  [ -n "$f" ] || { echo "no --fresh log for $st"; return 1; }
  tail -n 40 "$f"
  echo "log: $f"
}

# ---- the ALE leg (choice 6 after T3, and choice 9 alone), and EMCON, ALE answers and grants off when the run ends ----
# No question is asked anywhere (ROADMAP 4.1 rule 13, "No user gates"). Each start of the core is in EMCON, so --fresh
# grants no ALE answer there. After the release (emcon_ready) the leg (tools/ale_leg.py) walks SETTINGS > STEPS > ALE
# ANSWER on each station where it is not granted. Alex, 2026-11-30: "The station is never left answering calls after a test":
# the menu turns them off on both stations (standing_off) when its run ends, pass or fail, from one path
# (ale_off_all: the run's last step, or the trap on EXIT, INT, TERM and HUP).
# Har calls and Gangleri scans on its RSP2 (Alex, 2026-12-01: "make the test go the other way today"); the call
# opens with a scanning call and Gangleri's MAIN must show it heard (tools/ale_leg.py --scanning).
ALE_CALLER=${GALE_ALE_CALLER:-har}
ALE_CALLED=${GALE_ALE_CALLED:-gangleri}
ALE_SCANNING=${GALE_ALE_SCANNING:-yes}
ALE_OFF_DUE=   # set while this run may have left ALE answers on
ALE_LEG=       # the leg's outcome for the steps list: "exit N" or "not run: ..."
ALE_OFF=       # the off step's outcome
ALE_OFF_STATIONS="gangleri har"   # the stations the run's end step turns off (ale_trap sets it)

# Send the same verifier RLSU uses, even when the station checkout is older.
ale_off() {
  on "$1" python3 -I - off 4100 < "$REPO/tools/ale_off.py" 2>/dev/null
}

ale_off_all() {  # once per run, whichever path comes first; 0 when every station of the run says off: EMCON, ALE
  [ -n "$ALE_OFF_DUE" ] || return 0   # answers, grants (ALE_OFF_STATIONS, from ale_trap: both, or choice 3's one)
  ALE_OFF_DUE=
  local st out rc=0 one g=0 e=0 where
  local unkey_rc=0
  if [ -n "$T2_STOP" ]; then
    python3 -I "$REPO/tools/leg_stop.py" unkey || unkey_rc=1
    T2_STOP=
  fi
  where=$(ale_off_where)
  echo "== ALE answers off on $where (the run's end: never left answering calls)"
  for st in $ALE_OFF_STATIONS; do
    out=$(ale_off "$st"); one=$?
    echo "$st: ${out:-the core did not answer}"
    [ $one = 0 ] || { rc=1; echo "ALE ANSWERS MAY STILL BE ON at $st: turn them off on its kiosk (SETTINGS, a)"; }
  done
  ALE_OFF="exit $rc"
  echo "== standing grants off on $where (machine mode, auto-QSL and routing: stage 5's step grants them)"
  for st in $ALE_OFF_STATIONS; do
    out=$(grants_off "$st"); one=$?
    echo "$st: ${out:-the core did not answer}"
    [ $one = 0 ] || { g=1; echo "STANDING GRANTS MAY STILL BE ON at $st: turn them off on its kiosk (BBS-SETUP)"; }
  done
  GRANTS_OFF="exit $g"
  # Last, with the automatic modes off: only a station that this run released is taken out of EMCON (emcon_off).
  echo "== EMCON at the run's end on $where (never left in a radio silence that this run turned on)"
  for st in $ALE_OFF_STATIONS; do
    out=$(emcon_off "$st"); one=$?
    echo "$st: ${out:-the core did not answer}"
    [ $one = 0 ] || { e=1; echo "EMCON MAY STILL BE ON at $st: press F11 on its screen, read the question, then y"; }
  done
  EMCON_OFF="exit $e"
  [ $g = 0 ] || rc=1
  [ $e = 0 ] || rc=1
  [ $unkey_rc = 0 ] || rc=1
  return $rc
}

# emcon_off STATION: the run's end step for EMCON (tools/emcon_start.py end, on the station). Each restart starts the
# station in EMCON (Alex, 2026-12-28), and only the operator, or a test step that transmits, releases it. So a station
# that this run released is out of EMCON at the end (0), and a station that it did not release stays as it is (0, and
# the line says EMCON ON). 1: the core refused, gave no status, or started again after this run released it. 2: EMCON
# still reads on after the release.
EMCON_OFF_STEP="EMCON off on both stations"
EMCON_OFF=   # the EMCON off step's outcome
EMCON_READY=   # the stations that this run found or put out of EMCON (emcon_ready)
EMCON_START=   # emcon_ready's outcome: "exit N", or "refused (exit 2): <why>"
EMCON_START_STEP="EMCON on after the restart, nothing keyed, then released on both screens (F11, y)"
emcon_off() {
  local own=left
  case " $EMCON_READY " in *" $1 "*) own=own ;; esac
  on "$1" python3 -I - "$own" emcon 4100 2>/dev/null < "$REPO/tools/emcon_start.py"
}

# emcon_ready: before the first step that transmits, once per run. tools/emcon_start.py proves on each station that a
# core started in this run is in EMCON and keyed nothing, then releases it on the screen as the operator does.
emcon_ready() {
  local out rc why
  [ -z "$EMCON_START" ] || { [ "$EMCON_START" = "exit 0" ]; return; }
  echo "== $EMCON_START_STEP"
  out=$(python3 -I "$REPO/tools/emcon_start.py" --since "${RUN_T0:-$(date +%s)}"); rc=$?
  echo "$out"
  EMCON_READY=$(printf '%s\n' "$out" | sed -n 's/^EMCON READY //p' | paste -sd ' ' -)
  EMCON_START="exit $rc"
  if [ $rc = 2 ]; then
    why=$(printf '%s\n' "$out" | grep -m1 '^refused: ' | sed 's/^refused: //')
    EMCON_START="refused (exit 2)${why:+: $why}"
  fi
  echo "$EMCON_START_STEP: $EMCON_START"
  return $rc
}

# grants_off STATION: standing_off for machine, auto_qsl and routing through the station's core (127.0.0.1:4100),
# then status.keying read back through the same core. One line out. Exit 0 when none of the three reads on, 1 when
# the core refused or gave no status, 2 when one still reads on. The port is the script's argument, as ale_off's.
GRANTS_STEP="Standing grants off on both stations"
GRANTS_OFF=   # the grants' off step's outcome
grants_off() {
  on "$1" python3 -I - grants 4100 2>/dev/null <<'EOF'
import json, socket, sys
port = int(sys.argv[2]) if len(sys.argv) > 2 else 4100
MODES = ("machine", "auto_qsl", "routing")


def ask(req):
    f = socket.create_connection(("127.0.0.1", port), 15).makefile("rwb")
    f.write(json.dumps(req).encode() + b"\n")
    f.flush()
    line = f.readline()
    return json.loads(line) if line else {"ok": False, "error": "the core closed the connection"}


for m in MODES:
    r = ask({"cmd": "standing_off", "mode": m})
    if not (r.get("ok") is True and r.get("on") is False):
        print("not turned off: %s: %s" % (m, r.get("error")))
        sys.exit(1)
s = ask({"cmd": "status"})
if s.get("ok") is not True:
    print("not read back: status did not answer ok")
    sys.exit(1)
left = [m for m in ((s.get("keying") or {}).get("standing") or []) if m in MODES]
if left:
    print("standing grants still on after standing_off: %s" % ", ".join(left))
    sys.exit(2)
print("standing grants OFF (machine mode, auto-QSL, routing)")
sys.exit(0)
EOF
}

# ale_off_where: "both stations", or the one station the run turns off, as the steps list names it
ale_off_where() { [ "$ALE_OFF_STATIONS" = "gangleri har" ] && echo "both stations" || echo "$ALE_OFF_STATIONS"; }

ale_trap() {  # [STATION...] (both when none): from the run's start, ALE answers there go off however it ends
  ALE_OFF_DUE=1
  ALE_OFF_STATIONS=${*:-gangleri har}
  trap 'ale_off_all; wwv_release_all; remove_pin' EXIT
  trap 'if [[ -n ${t3_starting:-} ]]; then on gangleri "sudo -n systemctl --no-block stop gale-roundtrip"; fi
        ale_off_all; wwv_release_all; exit 130' INT TERM HUP
}

ale_untrap() {
  trap - EXIT INT TERM HUP
  if [[ -n $PIN_HEADER ]]; then trap remove_pin EXIT; fi
}

c_ale_leg() {  # the step; exit 4 from the leg (an ALE ANSWER row does not apply) is "not run": choice 6 cannot pass
  local b dl rc out
  b=$(busy) || { echo "refused: ${b:-a station cannot be asked}"; ALE_LEG="exit 2"; return 2; }
  dl=$(har_dummy)
  case $dl in
    ""|none) echo "refused: Har's DUMMY LOAD is not confirmed or cannot be read"; ALE_LEG="exit 2"; return 2 ;;
  esac
  local scan=()
  [ "$ALE_SCANNING" = yes ] && scan=(--scanning)
  out=$(python3 -I "$REPO/tools/ale_leg.py" --caller "$ALE_CALLER" --called "$ALE_CALLED" "${scan[@]}" "$@"); rc=$?
  echo "$out"
  lq_collect "$out"
  if [ $rc = 4 ] && [ "$#" = 0 ]; then
    ALE_LEG=$(printf '%s\n' "$out" | grep -m1 '^not run: ' || echo "not run")
    RUN_UNPROVEN=1
    echo "the ALE leg: $ALE_LEG"
    return 0
  fi
  ALE_LEG="exit $rc"
  echo "the ALE leg: exit $rc"
  return $rc
}

c_ale() {  # choice 9: the ALE leg alone, then EMCON, ALE answers and standing grants off on both stations
  local rc
  ale_trap
  emcon_ready; rc=$?
  if [ $rc = 0 ]; then c_ale_leg; rc=$?; else ALE_LEG="not run: EMCON: $EMCON_START"; fi
  ale_off_all || { [ $rc != 0 ] || rc=1; }
  ale_untrap
  lq_list
  echo "== steps"
  echo "ALE leg: ${ALE_LEG:-not run}"
  echo "$EMCON_OFF_STEP: ${EMCON_OFF:-not run}"
  echo "ALE answers off on both stations: ${ALE_OFF:-not run}"
  echo "$GRANTS_STEP: ${GRANTS_OFF:-not run}"
  return $rc
}

# c_idle_cpu: choice 10, the idle CPU notice check on its own (tools/idle_cpu_leg.py; Alex, 2026-12-06, asked how to cut
# the repeats: "Idle CPU check on its own"). Choice 6 no longer runs it. The check needs what choice 6's end steps left:
# no engineering take-over, no round trip running, and EMCON, ALE answers and standing grants off on both stations.
# It refuses (exit 2) on the first two, and turns the last three off itself before measuring (they are off commands
# only). It keys nothing. Its exit 2 (a station not idle long enough to measure) is reported as not measured, with
# its reasons.
c_idle_cpu() {
  local rc eng b out why res
  if ! eng=$(eng_marker); then
    echo "refused: $eng; nothing was run"
    return 2
  fi
  b=$(busy) || { echo "refused: ${b:-a station cannot be asked}; nothing was run"; return 2; }
  ale_trap
  ale_off_all; rc=$?
  ale_untrap
  if [ $rc = 0 ]; then
    out=$(python3 -u -I "$REPO/tools/idle_cpu_leg.py" | tee /dev/stderr); rc=$?
    if [ $rc = 2 ]; then
      why=$(printf '%s\n' "$out" | grep '^NOT MEASURED ' | sed 's/^NOT MEASURED //' | paste -sd ';' - | sed 's/;/; /g')
      res="not measured (exit 2)${why:+: $why}"
    else
      res="exit $rc"
    fi
  else
    res="not run"
  fi
  echo "== steps"
  echo "$EMCON_OFF_STEP: ${EMCON_OFF:-not run}"
  echo "ALE answers off on both stations: ${ALE_OFF:-not run}"
  echo "$GRANTS_STEP: ${GRANTS_OFF:-not run}"
  echo "Idle CPU notice raises and clears on both kiosks: $res"
  return $rc
}

# ---- the engineering kiosk: choices e1 to e17 ----
# Alex, 2026-12-04: the onboarding and characterization steps (step 0 checks, passband and carrier-point work, PTT
# timing, sweep, drive level, radio identify and the like) stay out of the operator appliance; they are the
# engineering kiosk, choices of this menu, not bound to the agent walk. Each runs on the station named, over ssh, from
# the station's own checkout (deploy/stations/<station>.map: repo greybeard-ale), and ends with that script's exit
# code. None asks anything.
# Design v2 section D ("Full control, own gates"): every choice but e12 runs inside the take-over, as
# `eng_takeover.py enter -- eng_direct.py eN`: the appliance is stopped, the choice reads CAT itself, and each key goes
# through tools/eng_gates.py (its take-over, dummy-load, service, and level gates) with an
# rsp2-record capture in the job's scratch. A keyed one first checks that no round trip runs on the station. e12 stays
# on the appliance path: the core's bench steps. e15 (#133) runs
# both stations at once from saga (tools/eng_pair.py). e16 runs on saga only (tools/station_logs_compare.py): it reads
# every dev and tester station's word logs over ssh, keys nothing and takes no station over.
ENG_CHECKOUT='~/greybeard-ale'
ENG_ENTER='sudo -n python3 -I tools/eng_takeover.py enter -- python3 -I tools/eng_direct.py'

eng_station() { case ${1:-} in gangleri|g) echo gangleri ;; har|h) echo har ;; *) return 1 ;; esac; }

# eng_run STATION WHAT CMD: CMD in the station's own checkout; its exit. Nothing goes on its stdin, so an ssh never
# reads the menu's own input.
eng_run() {
  local st=$1 what=$2 cmd=$3 rc
  echo "== $what on $st (its own checkout)"
  on "$st" "cd $ENG_CHECKOUT && $cmd" < /dev/null; rc=$?
  [ $rc = 255 ] && echo "$st: cannot be asked (ssh exit 255)"
  echo "$what on $st: exit $rc"
  return $rc
}

# eng_keyed STATION WHAT CMD: no round trip running there, then CMD
eng_keyed() {
  local st=$1 what=$2 cmd=$3 b rc
  b=$(busy "$st") || { echo "refused: ${b:-$st cannot be asked}; nothing was keyed"; return 2; }
  eng_run "$st" "$what" "$cmd"
}

# eng_direct STATION WHAT CHOICE: the choice inside the take-over on the station (tools/eng_direct.py)
eng_direct() {
  local st=$1 what=$2; shift 2
  eng_run "$st" "$what" "$ENG_ENTER $*"
}

# eng_direct_keyed STATION WHAT CHOICE: no round trip running there, then the choice inside the take-over; its gates
# are eng_gates'
eng_direct_keyed() {
  local st=$1 b
  b=$(busy "$st") || { echo "refused: ${b:-$st cannot be asked}; nothing was keyed"; return 2; }
  eng_direct "$@"
}

# c_eng_pair [KEYER]: e15, issue #133, on both stations from saga (tools/eng_pair.py); with KEYER, the cross-station
# coupling: KEYER keys, the other station's SDR records (eng_pair.py --cross KEYER)
c_eng_pair() {
  local b rc
  b=$(busy) || { echo "refused: ${b:-a station cannot be asked}; nothing was keyed"; return 2; }
  if [ -n "${1:-}" ]; then
    echo "== #133 cross-station: $1 keys a sweep; the other station's SDR records it (tools/eng_pair.py --cross)"
    python3 -I "$REPO/tools/eng_pair.py" --cross "$1" < /dev/null; rc=$?
  else
    echo "== #133: Har keys a sweep; Har's own SDR records it when it has one, else Gangleri's (tools/eng_pair.py)"
    python3 -I "$REPO/tools/eng_pair.py" < /dev/null; rc=$?
  fi
  echo "#133 on both stations: exit $rc"
  return $rc
}

# c_logs_compare [D]: e16, every dev and tester station's ALE word logs compared over the last D (default 24h), from
# saga (tools/station_logs_compare.py, which checks D and exits 2 on bad use). Alex, 2026-12-06: "add this to the
# engineering kiosks toolkit also". It keys nothing, takes no station over.
c_logs_compare() {
  local rc
  if [ ! -f "$REPO/tools/station_logs_compare.py" ]; then
    echo "REFUSED: e16: missing station_logs_compare.py: restore the checkout"; return 2
  fi
  local -a args=()
  local output
  if [ $# -gt 0 ]; then args=(--since "$1"); fi
  # The tool validates its own delta before reading logs. Defer the banner until it accepts it.
  output=$(python3 -I "$REPO/tools/station_logs_compare.py" "${args[@]}" < /dev/null 2>&1); rc=$?
  if [ "$rc" = 2 ]; then
    echo "REFUSED: e16: invalid time delta: give --since a positive number followed by m, h or d"
    return 2
  fi
  echo "== the station word logs over the last ${1:-24h}, every dev and tester station (tools/station_logs_compare.py)"
  printf '%s
' "$output"
  echo "station logs compared: exit $rc"
  return $rc
}

c_eng() {  # eN STATION [--since UTC, e4 only] [--input A|C, e3 only]; e15 takes both stations; e16 runs on saga
  local id=$1 st since= input=
  case $id in e[1-9]|e1[0-9]) ;; *) echo "REFUSED: engineering: no choice $id: select e1 through e19"; return 2 ;; esac
  if [ "$id" = e17 ]; then
    shift
    [[ ${1:-} == --payload && $# -ge 4 ]] || return 2
    engineering_preflight "$id" both || return 2
    eng_after_reboot gangleri
    eng_after_reboot har
    local state
    state=$(busy) || return 2
    [ -z "$state" ] || return 2
    python3 -I "$REPO/tools/eng_pair.py" "$@" < /dev/null
    return $?
  fi
  if [ "$id" = e16 ]; then
    if [ $# = 1 ]; then
      c_logs_compare
    elif [ $# = 3 ] && [ "$2" = --since ] && [ -n "$3" ]; then
      c_logs_compare "$3"
    else
      echo "REFUSED: $id: e16 takes no ${*:2}; nothing was run"; return 2
    fi
    return $?
  fi
  if [ "$id" = e15 ]; then
    local keyer=
    if [ "${2:-}" = --cross ]; then
      keyer=$(eng_station "${3:-}") \
        || { echo "REFUSED: $id: e15 --cross names the keying station: e15 --cross har or e15 --cross gangleri; nothing was run"; return 2; }
      [ $# -le 3 ] || { echo "REFUSED: $id: e15 takes no ${*:4}; nothing was run"; return 2; }
    else
      case ${2:-both} in both) ;; *) echo "REFUSED: $id: e15 runs on both stations: e15 or e15 both; nothing was run"; return 2 ;; esac
      [ $# -le 2 ] || { echo "REFUSED: $id: e15 takes no ${*:3}; nothing was run"; return 2; }
    fi
    engineering_preflight "$id" both || return 2
    eng_after_reboot gangleri
    eng_after_reboot har
    c_eng_pair $keyer
    return $?
  fi
  st=$(eng_station "${2:-}") || { echo "REFUSED: $id: name the station: $id gangleri or $id har; nothing was run"; return 2; }
  shift 2
  local E19_CALL=
  if [ $# -gt 0 ]; then
    if [ "$id" = e19 ] && [ $# = 2 ] && [ "$1" = --with-call ] && [ "$2" = har ] && [ "$st" = gangleri ]; then
      E19_CALL=har   # the call phase keys both stations into their dummy loads; off unless asked for
    elif [ "$id" = e4 ] && [ $# = 2 ] && [ "$1" = --since ] && [ -n "$2" ]; then
      since=" --since $(printf '%q' "$2")"
    elif [ "$id" = e3 ] && [ $# = 2 ] && [ "$1" = --input ] && { [ "$2" = A ] || [ "$2" = C ]; }; then
      input=" --input $2"   # the RSPdx A/C comparison, this run only; the scanner keeps the radio table's input
    else
      echo "REFUSED: $id: $id takes no $*; nothing was run"; return 2
    fi
  fi
  engineering_preflight "$id" "$st" || return 2
  eng_after_reboot "$st"
  case $id in
    e1) eng_direct "$st" "PC checks" e1 ;;
    e2) eng_direct "$st" "Radio identify" e2 ;;
    e3) eng_direct "$st" "SDR clips" "e3$input" ;;
    e4) eng_direct "$st" "Receive passband" "e4$since" ;;
    e5) eng_direct "$st" "Radio front end" e5 ;;
    e6) eng_direct "$st" "LDG tuner read-only walk" e6 ;;
    e7) eng_direct_keyed "$st" "TX passband" e7 ;;
    e8) eng_direct_keyed "$st" "TX passband sweep" e8 ;;
    e9) eng_direct_keyed "$st" "PTT timing" e9 ;;
    e10) eng_direct_keyed "$st" "Drive level" e10 ;;
    e11) eng_direct_keyed "$st" "TX chain" e11 ;;
    e12) eng_keyed "$st" "Bench key and PTT line" "python3 -I tools/bench_steps.py both" ;;
    e13) eng_direct_keyed "$st" "LDG tune walk" e13 ;;
    e14) eng_direct_keyed "$st" "Sweep leak (#132)" e14 ;;
    e18) eng_direct "$st" "RSP leakage into the radio" e18 ;;
    e19) c_e19 "$st" "$E19_CALL" ;;
  esac
}

# c_e19 STATION [CALLER]: the JITC ALE scan test (tools/jitc_scan.py, tools/jitc_call.py; docs/test-procedure.md, "e19"). The rate phase
# runs inside the take-over on STATION. With a CALLER, the call phase then runs from saga with both stations in normal
# operation, the call placed from the caller's kiosk as choice 9 places it; ALE answers, EMCON and grants are off on
# both at its end, however it ends. The report is kept here, under local/jitc-scan/. Exit: 1 a FAIL, else 2 a line not
# measured, else 0.
c_e19() {
  local st=$1 caller=${2:-} dir rc call_rc b dl
  dir=$REPO/local/jitc-scan/$(date -u +%Y%m%dT%H%M%SZ)
  mkdir -p "$dir" && chmod 700 "$dir" || { echo "REFUSED: e19: $dir cannot be made"; return 2; }
  if [ -n "$caller" ]; then   # before the station is taken over
    b=$(busy) || { echo "refused: ${b:-a station cannot be asked}; nothing was run"; return 2; }
    dl=$(har_dummy)
    case $dl in
      ""|none) echo "refused: Har's DUMMY LOAD is not confirmed or cannot be read; nothing was run"; return 2 ;;
    esac
    find_chrome || { echo "refused: no browser for the kiosk walk (GALE_CHROME); nothing was run"; return 2; }
  fi
  eng_direct "$st" "JITC ALE scan rate" e19 2>&1 | tee "$dir/report.txt"; rc=${PIPESTATUS[0]}
  if ! grep -q '^e19 RESULT: ' "$dir/report.txt"; then   # a refused take-over, a lost ssh, an ended session
    echo "NOT MEASURED: the scan rate phase gave no result (exit $rc)" | tee -a "$dir/report.txt"
    [ -z "$caller" ] || echo "NOT MEASURED: the call phase: not run" | tee -a "$dir/report.txt"
    echo "e19 report: $dir/report.txt"
    [ "$rc" = 1 ] && return 1
    return 2
  fi
  if [ -n "$caller" ]; then
    ale_trap
    emcon_ready > "$dir/emcon.txt" 2>&1; call_rc=$?   # the take-over's end started the core again: it is in EMCON
    tee -a "$dir/report.txt" < "$dir/emcon.txt"
    if [ "$call_rc" = 0 ]; then
      python3 -I "$REPO/tools/jitc_call.py" --caller "$caller" --called "$st" 2>&1 | tee -a "$dir/report.txt"
      call_rc=${PIPESTATUS[0]}
    fi
    ale_off_all || { [ "$call_rc" != 0 ] || call_rc=1; }
    ale_untrap
    if ! grep -q '^e19 call RESULT: ' "$dir/report.txt"; then
      echo "NOT MEASURED: the call phase gave no result (exit $call_rc)" | tee -a "$dir/report.txt"
      [ "$call_rc" = 1 ] || call_rc=2
    fi
    if [ "$rc" = 0 ] || { [ "$rc" = 2 ] && [ "$call_rc" = 1 ]; }; then rc=$call_rc; fi
  fi
  echo "e19 report: $dir/report.txt"
  return $rc
}

# ---- station steps: choice 6's steps by name, alone or in series (tools/harness.py's station targets) ----
# scripts/test-menu.sh steps NAME...: the named steps of choice 6, in the order given, each the same function choice 6
# runs, with choice 6's opening refusals (the engineering kiosk, a busy station: exit 2, nothing changed) and its end
# (EMCON, ALE answers and standing grants off on both stations and WWV given back, pass or fail, from the same trap).
# Setup gates both stations, but each fresh deploy can run independently. From T3 on, go_on checks
# station state after a red before allowing another leg. A step that reads this
# run's ALE call (word-label, lqa-service) is not run when the run's ALE leg did not pass. It asks nothing. It makes no
# T0 or T1 step: tools/harness.py runs those as their own targets. The names are tools/harness_targets.json's station
# targets (tests/test_harness.py holds the two lists equal).
STEP_NAMES="prekey scan-cleanup fresh-gangleri fresh-har t2-both frontend t3 ale standing emcon rlsu follow-on voice scan-services
word-label payload-modes tx-read collective key-order air-steps lqa-poll lqa-service"
STEP_MANUAL="first-send-live"  # reboot required, never scheduled by choice 6
FIRST_SEND_NOTE="first-send-live is never an unattended queue step. Reboot needs a person at the host to enter the disk passphrase on encrypted stations."
STEP_SETUP="prekey scan-cleanup fresh-gangleri fresh-har t2-both frontend"
STEP_ALE_OK=   # set when this run's ALE leg passed

step_known() { case " $(echo $STEP_NAMES) " in *" $1 "*) return 0 ;; *) return 1 ;; esac; }
step_setup() { case " $STEP_SETUP " in *" $1 "*) return 0 ;; *) return 1 ;; esac; }

step_needs_scan() {
  case $1 in
    ale|collective) [ "$ALE_SCANNING" = yes ] ;;
    scan-services|payload-modes|lqa-poll) return 0 ;;
    lqa-service) [ -n "$STEP_ALE_OK" ] ;;
    *) return 1 ;;
  esac
}

# step_run NAME: one station step; STEP_OUT gets its outcome for the steps list
step_run() {
  local rc=0 st
  STEP_OUT=
  # Named steps can omit either --fresh. Keep its holds and take any missing ones before the first scan.
  if step_needs_scan "$1"; then
    for st in gangleri har; do
      wwv_hold "$st" if-needed || { STEP_OUT="WWV hold failed on $st"; return 1; }
    done
  fi
  if ! step_setup "$1"; then   # the first step that can transmit, after any fresh setup of this list
    emcon_ready || { rc=$?; STEP_OUT="not run: EMCON: $EMCON_START"; return $rc; }
  fi
  case $1 in
    prekey)
      local -a defer=()
      for st in gangleri har; do
        [[ " $* " == *" fresh-$st "* ]] && defer+=("--defer-t2=$st")
      done
      c_prekey "${defer[@]}"; rc=$?; STEP_OUT=$PREKEY ;;
    scan-cleanup) c_scan_cleanup; rc=$?; STEP_OUT=$SCAN_CLEANUP ;;
    fresh-gangleri|fresh-har)
      st=${1#fresh-}
      chain_fresh "$st"; rc=$?
      if [ $rc = 0 ]; then wwv_hold "$st"; rc=$?; fi
      if [ $rc = 0 ]; then
        echo "== pre-key T2 on $st after --fresh"
        python3 -I "$REPO/tools/station_read.py" --prekey-station "$st"; rc=$?
        t2_result "$rc" "pre-key $st"
      fi
      STEP_OUT="exit $rc" ;;
    t2-both) c_t2_both; rc=$?; STEP_OUT="exit $rc" ;;
    frontend) c_frontend; rc=$?; STEP_OUT=$FRONTEND ;;
    t3) c_t3; rc=$?; STEP_OUT="exit $rc" ;;
    collective) c_ale_leg --collective; rc=$?; STEP_OUT=$ALE_LEG ;;
    ale) c_ale_leg --reply-windows --sis-delivery; rc=$?; STEP_OUT=$ALE_LEG; [ $rc = 0 ] && STEP_ALE_OK=1 ;;
    standing) c_standing; rc=$?; STEP_OUT=$STANDING ;;
    emcon) c_emcon; rc=$?; STEP_OUT=$EMCON ;;
    rlsu) c_rlsu; rc=$?; STEP_OUT=$RLSU ;;
    follow-on) c_follow_on; rc=$?; STEP_OUT=$FOLLOW_ON ;;
    voice) c_voice; rc=$?; STEP_OUT=$VOICE ;;
    scan-services) c_scan_services; rc=$?; STEP_OUT=$SCAN_SERVICES ;;
    word-label|lqa-service)
      if [ -z "$STEP_ALE_OK" ]; then
        STEP_OUT="not run: it reads this run's ALE call, and the ALE leg did not pass"
        return 0
      fi
      if [ "$1" = word-label ]; then c_word_label; rc=$?; STEP_OUT=$WORD_LABEL
      else c_lqa_service; rc=$?; STEP_OUT=$LQA_SERVICE; fi ;;
    payload-modes) c_payload_modes; rc=$?; STEP_OUT=$PAYLOAD_MODES ;;
    tx-read) c_tx_read; rc=$?; STEP_OUT=$TX_READ ;;
    key-order) c_key_order; rc=$?; STEP_OUT=$KEY_ORDER ;;
    air-steps) c_air_steps; rc=$?; STEP_OUT=$AIR_STEPS ;;
    lqa-poll) c_lqa_poll; rc=$?; STEP_OUT=$LQA_POLL ;;
  esac
  [ -n "$STEP_OUT" ] || STEP_OUT="exit $rc"
  return $rc
}

c_steps() {  # NAME...: see "station steps" above
  local name rc=0 eng bz i run_rc=0 fresh_failed= route
  local -a got=() rcs=()
  station_lock || return $?
  for name in "$@"; do   # before anything: no end step writes to a station that cannot be asked
    [[ $name != fresh-* ]] || route=$(station_route "${name#fresh-}") || { echo "$route"; return 2; }
  done
  detect_layout "" "$*" || return 2
  view_start
  RUN_T0=$(date +%s)
  if ! eng=$(eng_marker); then echo "refused: $eng; nothing was run"; return 2; fi
  if ! bz=$(busy); then echo "refused: ${bz:-a station cannot be asked}; nothing was changed"; return 2; fi
  if [ "$*" = "$STEP_MANUAL" ]; then
    python3 -I "$REPO/tools/first_send_live.py" "$GALE_FIRST_SEND_STATION"; rc=$?
    echo "== steps (name: exit code, or - when not run: outcome)"
    echo "$STEP_MANUAL: $rc: exit $rc"
    return "$rc"
  fi
  # The standalone follow-on step restores the grants it found, including an existing ALE ANSWER.
  [ "$*" = follow-on ] || ale_trap
  for name in "$@"; do got+=("not run"); rcs+=(-); done
  i=0
  for name in "$@"; do
    if [ -n "$fresh_failed" ] && [[ $name != fresh-* ]]; then break; fi
    echo "== step $name$PIN_HEADER"
    [ -z "${GALE_VIEW:-}" ] || python3 -I "$REPO/tools/agent_walk.py" view --step "step: $name" >/dev/null 2>&1
    step_run "${@:i+1}"; rc=$?
    got[$i]=$STEP_OUT
    rcs[$i]=$rc
    i=$((i + 1))
    if step_setup "$name"; then
      if [ "$rc" != 0 ]; then
        echo "setup step $name exit $rc"
        record_result "$rc"
        [[ $name = fresh-* ]] || break
        fresh_failed=1
      fi
    else
      go_on $rc "$name" "$STEP_OUT"; rc=$?
      [ $rc = 0 ] || break
    fi
  done
  rc=$run_rc
  ale_off_all || rc=1
  wwv_release_all || rc=1
  ale_untrap
  lq_list
  echo "== harness faults (known broken, logged; the run goes on where the stations read as it left them)"
  if [ ${#HARNESS_STEPS[@]} -gt 0 ]; then printf '%s\n' "${HARNESS_STEPS[@]}"; else echo "none"; fi
  echo "== steps (name: exit code, or - when not run: outcome)"
  i=0
  for name in "$@"; do echo "$name: ${rcs[$i]}: ${got[$i]}"; i=$((i + 1)); done
  echo "EMCON off on both stations: ${EMCON_OFF:-not run}"
  echo "ALE answers off on both stations: ${ALE_OFF:-not run}"
  echo "Standing grants off on both stations: ${GRANTS_OFF:-not run}"
  return $rc
}

engineering_preflight() {
  local id=$1 station=$2
  local -a flags=()
  case $id in
    e[1-6]|e18) flags+=(--read-only) ;;
    e19) [ -n "${E19_CALL:-}" ] || flags+=(--read-only) ;;
  esac
  python3 -I "$REPO/tools/station_read.py" --ready "$id" --engineering "$station" "${flags[@]}" || return 2
  station_lock || return 2
  printf '%s' "${MENU_NOTES:-}"
  unset MENU_NOTES
}

menu_preflight() {
  local n=$1 tier=$1 modes
  shift
  local -a flags=() pending=()
  case $n in
    5) tier=T2 ;;
    6) tier=choice6; flags+=(--prekey) ;;
    mode-matrix|steps|9) flags+=(--prekey) ;;
  esac
  python3 -I "$REPO/tools/station_read.py" --ready "$tier" "${flags[@]}" "$@" || return 2
  if [[ $n == mode-matrix && -z ${MATRIX_LISTS:-} ]]; then
    modes=list
  elif [ "$n" = 6 ] && [ -n "${T6_PAYLOAD_MODES:-}${T6_ARQ_MODE:-}" ]; then
    modes=check
  fi
  if [ -n "${modes:-}" ]; then
    MATRIX_LISTS=$(t6_mode_lists "$modes" 2>&1) || {
      echo "REFUSED: $tier: ${MATRIX_LISTS#refused: }: select listed modes"; return 2
    }
  fi
  if [[ $n = 6 || $n = mode-matrix ]] && [ -z "${T6_NO_T0_T1:-}" ]; then
    detect_layout quiet || return 2
  fi
  if [[ $n = 6 || $n = mode-matrix ]] && [ -z "${T6_NO_T0_T1:-}" ]; then
    local t
    for t in t0 t1; do
      python3 -I "$REPO/tools/test_slot.py" reuse "$REPO" "${t^^}" >/dev/null || pending+=("$t")
    done
    if (( ${#pending[@]} )); then
      if [[ -f "$REPO/tools/suite_release.py" ]]; then
        python3 -IB "$REPO/tools/harness.py" preflight "${pending[@]}" --slot choice6 || return 2
      else
        python3 -I "$REPO/tools/harness.py" preflight "${pending[@]}" --remote --slot choice6 || return 2
      fi
    fi
  fi
  case $n in 5|9|10) station_lock || return 2 ;; esac
}

menu_soak_log() {
  sed -u 's/^/soak /' | tee "$1"
}

run_choice() {  # N: run it, keep its output in its own log, end with the exit code and the log
  local manual=
  if [ "$1" = first-send-live ]; then
    echo "$FIRST_SEND_NOTE"
    if [[ ${2:-} == --help ]]; then
      echo "scripts/test-menu.sh first-send-live --station gangleri|har (interactive, under 300s from root mount on LUKS or boot otherwise)"
      return 0
    fi
    [[ -t 0 ]] || { echo "REFUSED: interactive terminal required"; return 2; }
    manual=yes
    if [ "$#" != 3 ] || [ "$2" != --station ]; then
      echo "REFUSED: first-send-live requires --station gangleri|har"; return 2
    fi
    GALE_FIRST_SEND_STATION=$3
    set -- steps first-send-live
  fi
  local plan group picked_steps payload arq MATRIX_LISTS picked_directions
  local -x GALE_MODE_LABEL= GALE_MODE_KEYS= GALE_MENU_RUN=
  if [[ $1 == mode-steps || ( $1 == mode-matrix && -z ${T6_MATRIX_PAYLOAD:-}${T6_MATRIX_ARQ:-} ) ]]; then
    group=${1#mode-}
    plan=$(python3 -I "$REPO/tools/mode_table.py" pick "$group") || return 2
    if [[ -z $plan ]]; then echo "No runnable $group rows"; return 0; fi
    IFS='|' read -r GALE_MODE_LABEL GALE_MODE_KEYS picked_steps payload arq picked_directions <<<"$plan"
    if [[ $group == steps ]]; then
      local -a names
      read -ra names <<<"$picked_steps"
      set -- steps "${names[@]}"
    else
      MATRIX_LISTS="$payload|$arq"
    fi
  fi
  local n=$1 log rc start
  log=$LOGDIR/$(date -u +%Y%m%dT%H%M%SZ)-$n${2:+-$2}.log
  # Menu recordings stay under local/ until the publisher creates an isolated results branch.
  if [[ $n == @(6|9|steps|mode-matrix) && -z $manual && -z $PIN_HEADER && ${GALE_NO_TABLE:-} != 1 ]]; then
    start=$(date -u +%Y-%m-%dT%H:%M:%SZ)
    GALE_MENU_RUN=$(python3 -I -c 'import uuid; print(uuid.uuid4().hex)') || return 2
    GALE_MENU_RUN+="-$n"
    log=$LOGDIR/$GALE_MENU_RUN.log
  fi
  local -a logger=(tee "$log")
  if [[ -n $PIN_HEADER ]]; then
    log=${log%.log}-${GALE_DEPLOY_COMMIT:0:12}.log
    echo "PINNED $GALE_DEPLOY_COMMIT" | tee "$log" || return 2
    logger=(tee -a "$log")
  fi
  case $n in
    5|6|9|10|mode-matrix|steps)
      local step
      local -a steps=()
      if [ "$n" = steps ]; then
        [ $# -gt 1 ] || { echo "REFUSED: steps: missing step: name one or more of: $(echo $STEP_NAMES)"; return 2; }
        steps=("${@:2}")
        for step in "${steps[@]}"; do
          if [ "$step" = "$STEP_MANUAL" ]; then
            if [[ -z $manual ]] || [[ ${GALE_FIRST_SEND_STATION:-} != @(gangleri|har) ]]; then
              echo "REFUSED: $FIRST_SEND_NOTE Run first-send-live alone with --station gangleri|har"; return 2
            fi
            continue
          fi
          step_known "$step" || { echo "REFUSED: steps: no step $step: select one of $(echo $STEP_NAMES)"; return 2; }
        done
      fi
      menu_preflight "$n" "${steps[@]}" > >(trap '' TERM INT HUP; exec "${logger[@]}") || return 2
      printf '%s' "${MENU_NOTES:-}"
      unset MENU_NOTES ;;
  esac
  if [[ $GALE_MODE_LABEL == soak ]]; then
    logger=(menu_soak_log "$log")
  fi
  case $n in
    1) c_status ;;
    2) c_fresh_end gangleri har ;;
    3) c_fresh_end gangleri ;;
    4) c_fresh_end har ;;
    5) c_t2 ;;
    6) c_update_t3 ;;
    mode-matrix) c_mode_matrix ;;
    7) c_show_t3 ;;
    8) c_tail_fresh "${2:-}" ;;
    9) find_chrome; c_ale ;;
    10) find_chrome; c_idle_cpu ;;
    steps) c_steps "${@:2}" ;;
    e*) c_eng "$n" "${@:2}" ;;
    *) echo "no choice $n"; return 2 ;;
  esac > >(trap '' TERM INT HUP; "${logger[@]}") 2>&1
  rc=$?
  sleep 0.2   # let tee finish writing
  if [[ -n $GALE_MENU_RUN ]]; then
    python3 -I "$REPO/tools/mode_table.py" finish-menu "$GALE_MENU_RUN" "$start" "$rc" || {
      echo "FAILED: publishing results for $GALE_MENU_RUN; log $log"
      return 5
    }
  fi
  if [ "$rc" = 2 ] && grep -Eq '^(soak )?REFUSED:' "$log"; then
    return 2
  fi
  echo "choice $n: exit $rc; log $log"
  return $rc
}

menu() {
  cat <<'EOF'

  greybeard-ale test menu (docs/test-procedure.md)
  1  Status: round trips running, Har's DUMMY LOAD, last T2 and T3
  2  Fresh: Gangleri, then Har (stops if Gangleri is not 0)
  3  Fresh Gangleri only
  4  Fresh Har only
     2 to 4 end with ALE answers and standing grants off on each station deployed, pass or fail, and leave it in
     EMCON (radio silence), as each restart does. To release it: F11 on its screen, read the question, then y
  5  T2 only (the preflight unit on Gangleri)
  6  T3: fresh Gangleri, fresh Har, T2 on both, gale-roundtrip, the ALE leg and collective calls, the station runs itself (stage 5),
     EMCON revokes every grant (stage 5), RLSU (stage 6), follow-on, the station voice step; continues independent legs after a red; then EMCON, ALE answers and standing grants off on
     both stations, pass or fail.
  7  Show the last T3 last.txt
  8  Show the tail of the last fresh log for a station
  9  The ALE leg alone: Har calls Gangleri by ALE while Gangleri scans; then EMCON, ALE answers and standing grants
     off on both stations, pass or fail
  10 Idle CPU notice raises and clears on both kiosks (tools/idle_cpu_leg.py); refuses while a round trip runs;
     keys nothing; reports not measured (exit 2) when a station is not idle long enough

  Engineering kiosk: onboarding and characterization, on one station from its own checkout
  (type the choice and the station, e.g. "e2 gangleri"; each asks nothing). Every choice but e12 takes the
  station over from the appliance while it runs (tools/eng_takeover.py, tools/eng_direct.py):
  e1   PC checks (scripts/m4_measure.sh --pc)
  e2   Radio identify, on CAT (tools/radio_identify.py --cat)
  e3   SDR clips, an unkeyed SDR capture (rsp2-record; "e3 gangleri --input A" or "--input C" for that input)
  e4   Receive passband and noise floor (tools/rx_passband.py; "e4 gangleri --since UTC" for recordings since)
  e5   Radio front end, raw, on CAT (tools/radio_frontend.py --cat --raw)
  e6   LDG tuner read-only walk (tools/ldg_tuner_walk.py --take-over), then the tuner primitive, unkeyed (tools/tuner_primitive.py live)
  Keyed into the dummy load through eng_gates; e7 to e11 and e14 take an SDR capture through each key and need
  the station's own SDR (e13 takes none):
  e7   TX passband, a 110A burst (gale_tx.py, -6 dBFS)
  e8   TX passband, swept tone (make_sweep; tx_passband's sweep reading and iq_leak)
  e9   PTT timing (a 1000 Hz tone)
  e10  Drive level (make_stairs; the SDR and the radio's meter)
  e11  TX chain, every 110A payload mode, decoded from the capture; 2400V and 3G ALE left out
  e12  Bench key, then PTT line (tools/bench_steps.py; the appliance path)
  e13  LDG tune walk (tools/ldg_tune_walk.py --take-over)
  e14  Sweep leak check, #132 (iq_leak, Gangleri)
  e15  Har's sweep leak on Har's own SDR, else Gangleri's, #133 (tools/eng_pair.py)
       "e15 --cross har" or "--cross gangleri": that station keys, the other station's SDR records (coupling)
  e18  RSP leakage into the radio's receive audio, keys nothing (RSP off, on, off on each automatic channel)
  e19  JITC ALE scan test on the station's SDR scanner: ten channels at 2 and 5 channels/s, keys nothing
       (about 15 min); "e19 gangleri --with-call har" also has Har call it twice into the dummy loads
  On saga, keying nothing and taking no station over:
  e17  Modem cross-capture into dummy load: e17 --payload 1200S C3200S D3S --count 1 [--cross har|gangleri]
  e16  Every dev and tester station's ALE word logs compared over the last 24h (tools/station_logs_compare.py);
       "e16 --since 6h" for another delta (m, h or d)
  first-send-live  Manual only. Reboot needs a person at the host for the disk passphrase. Never queue it.
  mode-matrix  Run picked payload and 5066 directions, or explicit T6_MATRIX lists
  mode-steps   Run picked named steps. With no work left, both commands soak passed rows.
       T6_NO_T0_T1=1 skips T0 and T1 for choice 6 and mode-matrix.
       T6_MATRIX_NO_SETUP=1 skips scan cleanup, --fresh, T2, front end and T3 for mode-matrix only.
       Both stations must match HEAD and pass manifest and pre-key checks.
  q  Quit
EOF
}

remove_pin() {
  [[ -n $PIN_HEADER ]] || return 0
  cd "$REPO" || exit 1
  git -C "$REPO" worktree remove --force "$GALE_PIN_TREE" || {
    echo "FAILED: cannot remove pinned checkout $GALE_PIN_TREE" >&2
    exit 1
  }
}

MENU_CHOICE=${1:-}
if [[ -v GALE_DEPLOY_COMMIT && $MENU_CHOICE != steps ]]; then
  echo "REFUSED: GALE_DEPLOY_COMMIT is for named station steps only"
  exit 2
fi
if [[ ${GALE_MENU_PARENT:-} != "$PPID" ]]; then
  case $MENU_CHOICE in
    6|9|10|mode-matrix|mode-steps|steps|first-send-live)
      exec python3 -I "$REPO/tools/leg_stop.py" bash "$REPO/scripts/test-menu.sh" "$@" ;;
  esac
fi
if [[ -f "$REPO/tools/suite_release.py" ]]; then
  [[ ! -v GALE_CORE_BIN && ! -v GALE_CORE_SERVICES ]] || exit 2
  [[ ! -v GALE_DEPLOY_COMMIT && ${2:-} != --dev-branch ]] || exit 2
  python3 -IB "$REPO/tools/suite_release.py" || exit 2
  export GALE_NO_TABLE=1
else
  self_update "$@"
fi
unset GALE_DEV_BRANCH
# Alpha comparison only. Keep main's harness, pinned write guards and no-table mode.
if [[ ${2:-} == --dev-branch ]]; then
  [[ $MENU_CHOICE == steps && ! -v GALE_DEPLOY_COMMIT && ${3:-} == test/b52-revert-0b3105a2-b22db760 ]] \
    || refuse_checkout "expected steps --dev-branch test/b52-revert-0b3105a2-b22db760 without another pin"
  export GALE_DEV_BRANCH="$3"
  shift 3
  ref="refs/remotes/saga/$GALE_DEV_BRANCH"
  timeout 8 git -C "$REPO" fetch --quiet --no-tags saga "+refs/heads/$GALE_DEV_BRANCH:$ref" 2>/dev/null \
    || refuse_checkout "cannot fetch comparison branch"
  if [[ ${1:-} == --restore-main ]]; then
    ref=refs/remotes/saga/main
    shift
  fi
  [[ $# -gt 0 ]] || refuse_checkout "name the station steps"
  set -- steps "$@"
  GALE_DEPLOY_COMMIT=$(git -C "$REPO" rev-parse --verify "$ref^{commit}") || refuse_checkout "missing comparison ref"
  export GALE_DEPLOY_COMMIT
fi
if [[ -v GALE_DEPLOY_COMMIT ]]; then
  pin=$(python3 -I "$REPO/tools/station_read.py" --pin 2>&1) || { echo "$pin"; exit 2; }
  GALE_DEPLOY_COMMIT=$pin
  export GALE_DEPLOY_COMMIT GALE_NO_TABLE=1 GALE_ALE_COMMIT="$GALE_DEPLOY_COMMIT"
  # Keep the current harness and logs on main. Only the deploy source is historical.
  GALE_PIN_TREE=$(mktemp -d "$TMPDIR/pinned.XXXXXXXX") || exit 2
  git -C "$REPO" worktree add -q --detach "$GALE_PIN_TREE" "$GALE_DEPLOY_COMMIT" || {
    rmdir "$GALE_PIN_TREE"
    refuse_checkout "cannot create pinned checkout"
  }
  export GALE_PIN_TREE
  PIN_HEADER=" PINNED ${GALE_DEPLOY_COMMIT:0:12}"
  trap remove_pin EXIT
  cd "$GALE_PIN_TREE" || exit 2
fi
if [ $# -ge 1 ]; then
  run_choice "$@"
  exit $?
fi
while :; do
  menu
  read -r -p "choice: " n || exit 0
  case $n in
    q|Q) exit 0 ;;
    6|9|10|mode-matrix|mode-steps)
      python3 -I "$REPO/tools/leg_stop.py" bash "$REPO/scripts/test-menu.sh" "$n" &
      supervisor=$!
      trap 'kill -TERM "$supervisor" 2>/dev/null; wait "$supervisor"; exit $?' TERM INT HUP
      wait "$supervisor"
      trap - TERM INT HUP ;;
    [1-9]) run_choice "$n" ;;
    e*) run_choice $n ;;
    *) echo "no choice $n" ;;
  esac
done
