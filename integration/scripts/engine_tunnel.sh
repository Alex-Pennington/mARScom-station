#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
#
# Link the radio host's ale-scan to the decode host's ale-engine through saga,
# with ssh keys saga already has (no new keys or open ports on either host):
#
#   gangleri 127.0.0.1:PORT --(ssh -R)--> saga 127.0.0.1:PORT --(ssh -L)--> munin 127.0.0.1:PORT
#
#   scripts/engine_tunnel.sh --radio HOST --engine HOST [--port 7373]
#
# Runs in the foreground until killed. On Gangleri: ale-scan --engine 127.0.0.1:PORT.
set -euo pipefail

RADIO= ENGINE= PORT=7373
while [ $# -gt 0 ]; do
  case $1 in
    --radio) RADIO=$2; shift 2 ;;
    --engine) ENGINE=$2; shift 2 ;;
    --port) PORT=$2; shift 2 ;;
    -h|--help) sed -n '3,12p' "$0"; exit 0 ;;
    *) echo "unknown option $1" >&2; exit 2 ;;
  esac
done
[ -n "$RADIO" ] && [ -n "$ENGINE" ] || { echo "--radio and --engine are required" >&2; exit 2; }
OPTS=(-o BatchMode=yes -o ExitOnForwardFailure=yes -o ServerAliveInterval=15 -o ServerAliveCountMax=3 -N)

ssh "${OPTS[@]}" -L "127.0.0.1:$PORT:127.0.0.1:$PORT" "$ENGINE" &
L=$!
ssh "${OPTS[@]}" -R "127.0.0.1:$PORT:127.0.0.1:$PORT" "$RADIO" &
R=$!
trap 'kill $L $R 2>/dev/null' EXIT INT TERM
echo "[engine_tunnel] $RADIO:127.0.0.1:$PORT -> saga -> $ENGINE:127.0.0.1:$PORT (ssh pids $L $R)" >&2
wait -n $L $R
echo "[engine_tunnel] a leg dropped; exiting" >&2
