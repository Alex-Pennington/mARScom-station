#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
#
# One deploy script for a station (ROADMAP 2026-11-30 rule 3, issue #34; docs/deploy-station.md).
#
#   scripts/deploy_station.sh --host STATION            deploy: copy from the checkouts at HEAD, write the manifest
#   scripts/deploy_station.sh --dry-run --host STATION  say what a deploy would copy, change nothing
#   scripts/deploy_station.sh --verify --host STATION   read-only: compare every running file to the manifest and the checkout
#   scripts/deploy_station.sh --parse --host STATION    print the map as kind, running path, source
#   scripts/deploy_station.sh --ssh HOST --verify --host STATION
#                                                       the same, run on HOST over ssh against HOST's own checkouts
#   scripts/deploy_station.sh --ssh HOST --host STATION  deploy on HOST from here, sending the runtimes its map pins
#   scripts/deploy_station.sh --fresh [--dry-run] [--bare-from DIR|HOST:DIR] --host STATION
#                                                       from saga: deploy the build, install bare files, start the core
#                                                       once, restart and check the guide runner, then run T2 (ROADMAP 4.1 rule 12); one command, its exit
#                                                       code the gate (tools/fresh_station.py; docs/deploy-station.md,
#                                                       "A fresh station"). Default bare files: the master on saga,
#                                                       ~/.local/share/greybeard-ale/station-bare-files
#
# STATION names deploy/stations/STATION.map under GALE_STATION_FILES or this checkout. It lists files the services
# execute or load, and the checkout file each comes from. The map is data; tools/deploy_station.py
# does the work. A deploy runs on the station itself (it refuses on any other host), copies each
# mapped copy, build and tree file to its running path (sudo -n where the owner needs it), keeps
# RUNNING.bak-deploy-<UTC> of each file it replaces, and writes /var/lib/greybeard-ale/deploy-manifest.json
# with the checkouts' commits, the time and, per file, the running path, source path, sha256, owner
# and mode. It never restarts anything: the caller restarts the services it changed.
#
# The manifest's manifest_id is the sha256 of its sorted file list with hashes (docs/deploy-station.md).
# --verify prints one "DIFF PATH: reason" line per difference and exits 1 when there is any, 0 when
# every mapped file matches both the manifest and the checkout; its last line names the manifest_id. With no manifest it fails: a check
# against the checkout alone never counts as passed. The round-trip harness's preflight calls it.
#
# Options: --manifest FILE (default /var/lib/greybeard-ale/deploy-manifest.json), --home DIR (what ~
# in the map means; default this user's home).
# Exit: 0 clean, 1 differences or a refused deploy, 2 bad arguments, an unreadable map or a wrong host.
set -euo pipefail

REPO=$(cd "$(dirname "$0")/.." && pwd)
HELPER=$REPO/tools/deploy_station.py
ACTION=deploy SSH= STATION= DRY= EXTRA=() BARE=
while [ $# -gt 0 ]; do
  case $1 in
    --verify) ACTION=verify; shift ;;
    --parse) ACTION=parse; shift ;;
    --fresh) ACTION=fresh; shift ;;
    --bare-from) [ $# -ge 2 ] || { echo "deploy_station: --bare-from needs DIR or HOST:DIR" >&2; exit 2; }; BARE=$2; shift 2 ;;
    --dry-run) DRY=--dry-run; shift ;;
    --ssh) [ $# -ge 2 ] || { echo "deploy_station: --ssh needs a host" >&2; exit 2; }; SSH=$2; shift 2 ;;
    --manifest|--home) [ $# -ge 2 ] || { echo "deploy_station: $1 needs a value" >&2; exit 2; }; EXTRA+=("$1" "$2"); shift 2 ;;
    -h|--help) sed -n '3,35p' "$0"; exit 0 ;;
    --host) [ $# -ge 2 ] || { echo "deploy_station: --host needs a station" >&2; exit 2; }
            [ -z "$STATION" ] || { echo "deploy_station: one --host" >&2; exit 2; }; STATION=$2; shift 2 ;;
    *) echo "deploy_station: unknown argument $1 (the station goes after --host)" >&2; exit 2 ;;
  esac
done
[ -n "$STATION" ] || { echo "usage: deploy_station.sh [--verify|--dry-run|--parse|--fresh] [--ssh HOST] --host STATION" >&2; exit 2; }
case $STATION in *[!a-z0-9-]*) echo "deploy_station: station name: letters, digits, - only" >&2; exit 2 ;; esac
MAP=$(python3 -I "$REPO/tools/station_files.py" resolve "deploy/stations/$STATION.map") || exit 2

if [ "$ACTION" = fresh ]; then
  [ ${#EXTRA[@]} -eq 0 ] || { echo "deploy_station: --fresh takes no --manifest or --home" >&2; exit 2; }
  ARGS=(run --host "$STATION")
  [ -z "$DRY" ] || ARGS+=(--dry-run)
  [ -z "$BARE" ] || ARGS+=(--bare-from "$BARE")
  [ -z "$SSH" ] || ARGS+=(--ssh "$SSH")
  exec python3 -I "$REPO/tools/fresh_station.py" "${ARGS[@]}"
fi
[ -z "$BARE" ] || { echo "deploy_station: --bare-from is for --fresh" >&2; exit 2; }

if [ -z "$SSH" ]; then
  exec python3 -I "$HELPER" "$ACTION" $DRY --map "$MAP" --map-name "deploy/stations/$STATION.map" "${EXTRA[@]}"
fi

# A deploy over ssh: tools/deploy_station.py ssh-deploy sends the helper, then any runtime the map
# names that HOST does not have (fetched into this checkout's local/runtimes and checked against
# its pin first), on one stdin (docs/deploy-station.md, "The deploy-owned runtime").
if [ "$ACTION" = deploy ]; then
  [ -n "$DRY" ] || python3 -I "$REPO/tools/fresh_station.py" saga-main || exit 2   # a commit not on saga main is not deployed (#230); a dry run changes nothing
  exec python3 -I "$HELPER" ssh-deploy --ssh "$SSH" $DRY --map "$MAP" --map-name "deploy/stations/$STATION.map" "${EXTRA[@]}"
fi

# Verify and parse over ssh: the helper goes on stdin, the map as base64, and HOST's own checkouts are the source.
B64=$(python3 -I "$HELPER" map-b64 --map "$MAP")
q() { printf '%q' "$1"; }
REMOTE="python3 -I - $ACTION $DRY --map-b64 $B64 --map-name $(q "deploy/stations/$STATION.map")"
for x in "${EXTRA[@]}"; do REMOTE+=" $(q "$x")"; done
python3 -I "$REPO/tools/station_files.py" helper | ssh -o BatchMode=yes "$SSH" "$REMOTE"
