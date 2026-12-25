#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
# From greybeard-ale-public scripts/ale_engine_station.sh at 7b1393ca, unchanged below. Installed by
# scripts/install.sh stage 9; where the text says Gangleri, read the station.
#
# The station's own ale-engine on Gangleri: every visit is decoded here first
# (docs/decode-routing.md). Run as user unit ale-engine (scripts/install_scan_unit.sh).
#
#   scripts/ale_engine_station.sh
#
# What it does:
#   - listens on 127.0.0.1:$GALE_ENGINE_PORT (default 7373, set and empty too; 1 to 65535,
#     anything else is refused), the scanner's --engine, which scripts/ale_scan_gangleri.sh
#     takes from the same setting; words tagged "station"; status to
#     local/engine_status.json (the core reads it there); the words themselves reach the
#     day log through ale-scan, so its own stdout goes nowhere
#   - GALE_ENGINE_THREADS decoder threads (default 4: two of Gangleri's six cores stay
#     with the radio, sdrplay and WWV)
#   - captures to $GALE_CAPTURES (default local/captures). One set under $GALE_STORE
#     (default /srv/greybeard-store) is used under the store-loss rules of
#     scripts/ale_scan_gangleri.sh: not while the scanner's store-failed marker
#     ($XDG_RUNTIME_DIR/ale-scan.store-failed) is under 60 min old, and only when the store
#     is a mount point, not read-only and takes a synced write within
#     GALE_STORE_PROBE_SECS (default 10). Otherwise local/fallback/captures, with one
#     "STORE NOT MOUNTED" line. A store that fails while it runs: --captures-fallback
#     takes over (local/fallback/captures).
#   - at a start on the store, first moves local/fallback/captures into it
#     (tools/store_catchup.py, one "catch-up:" line)
#   - the modem verdict on each closed capture (--on-capture, nice 10) when the modem
#     programs m110a_rx and m110d_rx are in ~/greybeard-ale/bin (scripts/deploy_gangleri.sh
#     puts them there). The hook is this checkout's tools/modem_verdict.py, never a copy:
#     it imports content_check, gale_rx, rx_events and m110a_check from beside itself, and
#     a copy in bin/ has none of them and goes stale when the checkout moves (issue #25);
#     with the hook more than GALE_OFFLOAD_AFTER s of capture audio behind (default 600),
#     closed captures are marked for the overflow engine, which the scanner ships them to
#   - by service (the service tables through tools/scan_set.py; docs/station-controller.md,
#     "The scanner"): each worked service's captures go to its table's captures folder, with
#     its fallback's captures/ when the store is down, and a catch-up at a start under that
#     fallback's .catchup-captures.lock. The base service (scan_set.py base) takes the
#     channels no plan names a service for (a net schedule's slot plans): --captures. Every
#     other worked service names its channels by its scan plan (--service-plan), and one whose
#     windows may not go to the overflow engine is --local-only. A change to the tables is a
#     restart of this unit and the scanner's.
set -uo pipefail
cd "$(dirname "$0")/.." || exit 1
mkdir -p local
say() { echo "[ale_engine_station] $(date -u +%Y-%m-%dT%H:%M:%SZ) $*" >&2; }
PORT=${GALE_ENGINE_PORT:-7373}  # the scanner's --engine port (scripts/ale_scan_gangleri.sh, the same checks)
case $PORT in '' | *[!0-9]* | 0*) say "refusing: GALE_ENGINE_PORT is a port, 1 to 65535: $PORT"; exit 2 ;; esac
[ "$PORT" -le 65535 ] || { say "refusing: GALE_ENGINE_PORT is a port, 1 to 65535: $PORT"; exit 2; }
. scripts/lib_store.sh
store_init
STATION=$PWD
TERMINAL_DIR=${GALE_TERMINAL_DIR:-$STORE/greybeard-ale/$(hostname -s)}
FOLDERS=$(python3 -I tools/scan_set.py folders --station-dir "$STATION" --store "$TERMINAL_DIR" 2>local/.engine-set.err) \
  || { say "refusing: the service tables: $(tail -1 local/.engine-set.err)"; exit 2; }
BASE=$(python3 -I tools/scan_set.py base --station-dir "$STATION" 2>/dev/null)
/bin/rm -f local/.engine-set.err
[ -n "$BASE" ] || { say "refusing: no worked service has a table"; exit 2; }
# One service's captures folder, after the store checks and its catch-up: CAPS.
svc_captures() {  # SERVICE CAPTURES FALLBACK
  local s=$1 caps=$2 fb=$3/captures
  mkdir -p "$fb"
  if on_store "$caps"; then
    if store_ok "$caps"; then
      # The captures' catch-up lock is shared with the launcher's; a short wait, then this
      # pass skips (the next start moves them). The engine is not running yet.
      CS=$(secs GALE_STORE_CATCHUP_SECS 600)
      CU=$(timeout -k 5 "$CS" flock -E 75 -w 10 "$3/.catchup-captures.lock" python3 -I tools/store_catchup.py \
           --captures "$fb" "$caps" --no-settle 2>&1)
      [ $? = 75 ] && CU="catch-up: $s captures skipped (another catch-up holds the lock); the next start moves them"
      [ -n "$CU" ] && say "$CU"
    else
      say "STORE NOT MOUNTED: $STORE $WHY; $s captures to $fb"
      caps=$fb
    fi
  fi
  mkdir -p "$caps" || { say "cannot create $caps"; exit 1; }
  CAPS=$caps
}
SVCS=()
CAPTURES= FALLBACK= BASE_OV=0
while IFS=$'\t' read -r s _w c _sp _st fb ov _ident plan; do
  [ -n "$s" ] || continue
  svc_captures "$s" "$c" "$fb"
  if [ "$s" = "$BASE" ]; then
    CAPTURES=$CAPS FALLBACK=$fb/captures BASE_OV=$ov
    continue
  else
    [ "$plan" = - ] && { say "refusing: service $s has a net schedule but is not the base service"; exit 2; }
    SVCS+=(--service-plan "$s" "$plan" --service-captures "$s" "$CAPS" --service-captures-fallback "$s" "$fb/captures")
  fi
  [ "$ov" = 1 ] || SVCS+=(--local-only "$s")
done <<< "$FOLDERS"
[ "$CAPTURES" ] || { say "refusing: the base service $BASE has no folders"; exit 2; }
BIN=${GALE_BIN:-$HOME/greybeard-ale/bin}

HOOK=()
VERDICT=$STATION/tools/modem_verdict.py
if [ -x "$BIN/m110a_rx" ] && [ -x "$BIN/m110d_rx" ] && [ -f "$VERDICT" ]; then
  export GALE_M110A_RX=$BIN/m110a_rx GALE_M110D_RX=$BIN/m110d_rx
  # The hook's limit (docs/decode-routing.md, "The station engine's verdict hook"): a net
  # slot's recording runs to its visit's end, at most 3600 s (ale_scan_gangleri.sh
  # --max-hold-secs), and stays whole. Measured on Gangleri 2026-11-29 with the content check:
  # 1389 s for a 3598 s net recording (0.386 s per audio second); the limit is about twice that.
  HOOK=(--on-capture "nice -n 10 /usr/bin/python3 -I $VERDICT" --on-capture-timeout "$(secs GALE_HOOK_TIMEOUT 2800)")
  [ -x "$BIN/modem_tx_wav" ] && [ -f "$BIN/reencode_check.py" ] \
    || say "no modem_tx_wav or reencode_check.py in $BIN (scripts/deploy_gangleri.sh): 110A verdicts are UNVERIFIED here"
  # Captures are marked for the overflow engine only when the base service's table allows it.
  [ "$BASE_OV" = 1 ] && HOOK+=(--offload-after "$(secs GALE_OFFLOAD_AFTER 600)")
else
  say "no modem programs in $BIN (scripts/deploy_gangleri.sh): captures get no verdict here"
fi
say "starting: base service $BASE, captures $CAPTURES, $(cat DEPLOYED_COMMIT 2>/dev/null)"
exec build/ale-engine --listen "127.0.0.1:$PORT" --tag station --threads "$(secs GALE_ENGINE_THREADS 4)" \
  --status local/engine_status.json --captures "$CAPTURES" --captures-fallback "$FALLBACK" "${SVCS[@]}" "${HOOK[@]}" >/dev/null
