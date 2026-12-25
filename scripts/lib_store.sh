# SPDX-License-Identifier: GPL-3.0-or-later
# From greybeard-ale-public scripts/lib_store.sh at 7b1393ca, unchanged below.
#
# Sourced by the station's own services (scripts/ale_engine_station.sh,
# scripts/ale_records_station.sh): the data store's checks, as scripts/ale_scan_gangleri.sh
# makes them for the scanner.
#
#   store_init        sets STORE (GALE_STORE, default /srv/greybeard-store), PROBE_SECS
#                     (GALE_STORE_PROBE_SECS, default 10) and MARKER (the scanner's
#                     $XDG_RUNTIME_DIR/ale-scan.store-failed)
#   on_store PATH     true when PATH is the store or under it
#   store_ok DIR      true when DIR on the store may be used: no store failure in the last
#                     60 min (the marker), a mount point, not read-only, and a synced write
#                     in DIR within PROBE_SECS. Each step runs under timeout. Sets WHY when not.
#   secs VAR DEFAULT  VAR when it is a positive integer, DEFAULT otherwise

secs() { [[ ${!1:-} =~ ^[1-9][0-9]{0,5}$ ]] && echo "${!1}" || echo "$2"; }

store_init() {
  STORE=${GALE_STORE:-/srv/greybeard-store}
  while [[ $STORE == ?*/ ]]; do STORE=${STORE%/}; done
  PROBE_SECS=$(secs GALE_STORE_PROBE_SECS 10)
  MARKER=${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/ale-scan.store-failed
}

on_store() { case $1 in "$STORE" | "$STORE"/*) return 0 ;; esac; return 1; }

store_ok() {  # DIR
  local t why now o opt
  if { read -r t why < "$MARKER"; } 2>/dev/null && [[ $t =~ ^[0-9]+$ ]]; then
    now=$(date +%s)
    [ $((now - t)) -lt 3600 ] && { WHY="failed $(( (now - t) / 60 )) min ago (${why:-reason not kept})"; return 1; }
  fi
  timeout -k 2 "$PROBE_SECS" mountpoint -q "$STORE" </dev/null >/dev/null 2>&1 \
    || { WHY="is not mounted, or its mount check timed out"; return 1; }
  o=$(timeout -k 2 "$PROBE_SECS" findmnt -n -o OPTIONS,FS-OPTIONS -T "$STORE" </dev/null 2>/dev/null) \
    || { WHY="findmnt failed or timed out"; return 1; }
  for opt in ${o//,/ }; do [ "$opt" = ro ] && { WHY="is mounted read-only"; return 1; }; done
  timeout -k 2 "$PROBE_SECS" bash -c 'trap "" TERM; mkdir -p -- "$1" && f=$1/.station-probe.$$ &&
    dd if=/dev/zero of="$f" bs=64 count=1 conv=fsync status=none &&
    ln -- "$f" "$f.l" && rm -f -- "$f.l" "$f"' probe "$1" \
    </dev/null >/dev/null 2>&1 || { WHY="is not writable: the write probe in $1 failed or timed out"; return 1; }
}
