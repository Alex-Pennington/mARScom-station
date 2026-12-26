#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
#
# From greybeard-ale-public scripts/ale_records_station.sh at 7b1393ca, unchanged below. Installed by
# scripts/install.sh stage 9 with the receiver; where the text says Gangleri, read the station.
#
# The station's records on Gangleri, beside its own engine: everything stays on Gangleri,
# munin is only extra compute (Alex, 2026-11-26). Run by user units ale-lqa and ale-health
# (scripts/install_scan_unit.sh).
#
#   scripts/ale_records_station.sh lqa       follow the word log into the LQA database
#   scripts/ale_records_station.sh health    one health check (ale-health.timer: every 5 min). GALE_NO_SCANNER=1: a host
#                                            with no scanner (tools/ale_health.py --no-scanner)
#
# lqa: per service (the service tables through tools/scan_set.py; docs/services.md, "Data"):
#   tools/lqa_db.py --follow over each worked service's day word logs (its word_log) into its
#   own database, its store/lqa/lqa.sqlite; the base service's (scan_set.py base) is
#   $GALE_LQA/lqa.sqlite when GALE_LQA is set, where the core looks. Each service's rows are
#   its own. The unit restarts them all when one follower ends. health: tools/ale_health.py on local/engine_status.json, writing health.json
#   and health.log to $GALE_HEALTH (default local/).
# A directory set under the store ($GALE_STORE, default /srv/greybeard-store) is used under
# the scanner's store-loss rules (scripts/lib_store.sh); otherwise local/fallback/ (words/,
# lqa/, health/; for lqa, each service's own fallback) with one "STORE NOT MOUNTED" line. At a start on the store, the fallback's
# LQA rows are merged in (lqa_db.py --merge-from; the fallback database is removed once every
# row is there) and its health.log is appended.
set -uo pipefail
cd "$(dirname "$0")/.." || exit 1
mkdir -p local
say() { echo "[ale_records_station] $(date -u +%Y-%m-%dT%H:%M:%SZ) $*" >&2; }
. scripts/lib_store.sh
store_init

HEALTH=${GALE_HEALTH:-local}
# DIR FALLBACK: DIR when it is off the store or the store passes; FALLBACK otherwise.
place() {
  if on_store "$1" && ! store_ok "$1"; then
    say "STORE NOT MOUNTED: $STORE $WHY; using $2"
    echo "$2"
  else
    echo "$1"
  fi
}

case ${1:-} in
  lqa)
    TERMINAL_DIR=${GALE_TERMINAL_DIR:-$STORE/greybeard-ale/$(hostname -s)}
    FOLDERS=$(python3 -I tools/scan_set.py folders --station-dir "$PWD" --store "$TERMINAL_DIR" 2>/dev/null) \
      || { say "refusing: the service tables cannot be read"; exit 2; }
    BASE=$(python3 -I tools/scan_set.py base --station-dir "$PWD" 2>/dev/null)
    PIDS=()
    while IFS=$'\t' read -r sv words _c _sp store fb _rest; do
      [ -n "$sv" ] || continue
      lqa=$store/lqa
      [ "$sv" = "$BASE" ] && [ -n "${GALE_LQA:-}" ] && lqa=$GALE_LQA
      W=$(place "$words" "$fb/words")
      D=$(place "$lqa" "$fb/lqa")
      mkdir -p "$W" "$D" || exit 1
      FB=$fb/lqa/lqa.sqlite
      if [ "$D" != "$fb/lqa" ] && [ -f "$FB" ]; then
        if out=$(python3 -I tools/lqa_db.py --db "$D/lqa.sqlite" --merge-from "$FB"); then
          say "catch-up: $sv LQA rows from $FB merged: $out"
          /bin/rm -f "$FB" "$FB-journal" "$FB-wal" "$FB-shm"
        else
          say "catch-up: $sv LQA merge from $FB incomplete ($out); it stays"
        fi
      fi
      say "LQA $sv: $W/words-*.jsonl into $D/lqa.sqlite"
      python3 -I tools/lqa_db.py --db "$D/lqa.sqlite" --words-prefix "$W/words" --follow &
      PIDS+=($!)
    done <<< "$FOLDERS"
    [ ${#PIDS[@]} -gt 0 ] || { say "refusing: no worked service has a table"; exit 2; }
    trap 'kill "${PIDS[@]}" 2>/dev/null' EXIT TERM INT
    wait -n
    rc=$?
    say "an LQA follower ended ($rc); stopping the others"
    exit "$rc" ;;
  health)
    H=$(place "$HEALTH" local/fallback/health)
    mkdir -p "$H" || exit 1
    FB=local/fallback/health
    if [ "$H" != "$FB" ] && [ -f "$FB/health.log" ]; then
      cat "$FB/health.log" >> "$H/health.log" && /bin/rm -f "$FB/health.log" "$FB/health.json"
    fi
    exec python3 -I tools/ale_health.py --dir local --out "$H" ${GALE_NO_SCANNER:+--no-scanner} ;;
  *)
    echo "usage: ale_records_station.sh lqa|health" >&2; exit 2 ;;
esac
