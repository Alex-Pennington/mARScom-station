#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
#
# From greybeard-ale-public scripts/ale_catchup_station.sh at 7b1393ca, unchanged below. Installed by
# scripts/install.sh stage 9 with the receiver; where the text says Gangleri, read the station.
#
# The periodic catch-up on Gangleri (user unit ale-catchup.timer, every 10 min): what the
# fallback holds (local/fallback/words, local/fallback/captures, local/fallback/results) goes into the data store
# while the scanner and the station engine run, so nothing waits for the next start to be
# seen by the core (docs/decode-routing.md, "The data store").
#
#   scripts/ale_catchup_station.sh
#
# Only when the store passes its checks (scripts/lib_store.sh: the store-failed marker, a
# mount point, not read-only, a synced write in each target). tools/store_catchup.py runs
# with --skip-open: a file some process still has open (a capture being written, a day log
# still on its fallback file) is left for a later pass; and a day file the day log may write
# (today's, yesterday's) is only appended to, under its lock. Each set takes the same lock
# as the launcher's and the station engine's catch-ups (local/.catchup-words.lock,
# local/.catchup-captures.lock), waited for 10 s, else that set is skipped this pass.
# By service (the service tables through tools/scan_set.py; docs/station-controller.md, "The
# scanner"): each worked service's fallback (its table's fallback folder: words/, captures/,
# results/) goes into its own word_log and captures, under that fallback's own locks. A
# folder not on the store has nothing to do.
set -uo pipefail
cd "$(dirname "$0")/.." || exit 1
say() { echo "[ale_catchup_station] $*" >&2; }
. scripts/lib_store.sh
store_init
TERMINAL_DIR=${GALE_TERMINAL_DIR:-$STORE/greybeard-ale/$(hostname -s)}
FOLDERS=$(python3 -I tools/scan_set.py folders --station-dir "$PWD" --store "$TERMINAL_DIR" 2>/dev/null) \
  || { say "refusing: the service tables cannot be read"; exit 2; }
SECS=$(secs GALE_STORE_CATCHUP_SECS 600)
run() {  # LOCK WHAT ARGS...
  local lock=$1 what=$2 out rc; shift 2
  out=$(timeout -k 5 "$SECS" flock -E 75 -w 10 "$lock" python3 -I tools/store_catchup.py --skip-open "$@" 2>&1)
  rc=$?
  case $rc in
    75) say "catch-up: $what skipped (another catch-up holds $lock); the next pass moves it" ;;
    124 | 137) say "catch-up: $what not done within $SECS s; the next pass goes on" ;;
    *) [ -n "$out" ] && say "$out" ;;
  esac
}
while IFS=$'\t' read -r sv WORDS CAPTURES _sp _st FB _rest; do
  [ -n "$sv" ] || continue
  if on_store "$WORDS" && [ -d "$FB/words" ]; then
    if store_ok "$WORDS"; then run "$FB/.catchup-words.lock" "$sv words" --words "$FB/words/words" "$WORDS/words"
    else say "store not usable for $sv words: $STORE $WHY"; fi
  fi
  if on_store "$CAPTURES" && { [ -d "$FB/captures" ] || [ -d "$FB/results" ]; }; then
    if store_ok "$CAPTURES"; then run "$FB/.catchup-captures.lock" "$sv captures" --captures "$FB/captures" "$CAPTURES" \
      --results "$FB/results" "$CAPTURES"
    else say "store not usable for $sv captures: $STORE $WHY"; fi
  fi
done <<< "$FOLDERS"
exit 0
