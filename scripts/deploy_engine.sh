#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
#
# Put ale-engine on munin as the station's overflow engine and run it as a user service.
# Everything of record stays on Gangleri; munin is only extra compute (Alex, 2026-11-26).
#
#   scripts/deploy_engine.sh --host HOST [--port 7373] [--no-start]
#                            [--no-modems] [--dry-run DIR]
#
# --no-modems is accepted and changes nothing: munin gets overflow decode only (Tyr, 2026-11-26).
# --dry-run DIR builds here, touches no host: files to DIR/files/, units to DIR/units/,
#   DIR/install.list (one "LOCAL -> HOST:PATH" per file), the remote commands to DIR/remote.sh.
#
# Builds ale-engine here (saga and munin are both Ubuntu 24.04, glibc 2.39, so the
# binary runs there as is), copies it to ~/greybeard-ale/bin on the host, and runs it
# as enabled user unit ale-engine (survives reboot), listening on 127.0.0.1:PORT only.
# Its words go back to the station over the link and nowhere here (stdout to /dev/null);
# the unit's journal has the log. It runs at nice 19 with idle I/O, below gale-rx on munin.
# munin gets overflow decode only: no modem detectors, no modem verdict and no capture hook, so
# none of gale-rx's code (gale_rx.py, cat_guard.py, radio_mode.py) and no RX event writer
# (GALE_RX_EVENTS) are shipped or run there. A leftover ale-verdict-pending unit from an older
# deploy is stopped and disabled. Modem verdicts are Gangleri's.
# munin is the overflow engine (docs/decode-routing.md): its words are tagged "remote", and
# with --return-files every capture, sidecar, verdict and payload goes back to the station
# that sent the visit and is deleted here once the station has it: munin keeps no audio.
# Its captures go to ~/greybeard-ale/local/overflow, a directory of their own: what
# local/captures held before is history, moved once by scripts/migrate_munin_records.sh,
# never sent over the link.
# Install order: munin's engine and Gangleri change together, with Gangleri's scanner
# stopped across both (docs/decode-routing.md, "Install order"): an older scanner misreads
# this engine's ACK_REFUSED, and an older engine takes one front end at a time, so a newer
# scanner's spool drain cannot reach it while the live link holds it.
# The LQA database and the health check run on Gangleri (scripts/install_scan_unit.sh):
# units ale-lqa and ale-health.timer here are stopped and disabled. Reach the engine from
# Gangleri through its LAN ssh link (Host munin-ale); scripts/engine_tunnel.sh is the relay
# through saga.
set -euo pipefail

HOST= PORT=7373 START=1 DRY=
while [ $# -gt 0 ]; do
  case $1 in
    --host) HOST=$2; shift 2 ;;
    --port) PORT=$2; shift 2 ;;
    --no-start) START=0; shift ;;
    --lqa-only) echo "--lqa-only: the LQA database runs on Gangleri now (scripts/install_scan_unit.sh)" >&2; exit 2 ;;
    --no-modems) shift ;;
    --dry-run) DRY=$2; shift 2 ;;
    -h|--help) sed -n '3,27p' "$0"; exit 0 ;;
    *) echo "unknown option $1" >&2; exit 2 ;;
  esac
done
[ -n "$HOST$DRY" ] || { echo "--host HOST is required" >&2; exit 2; }
REPO=$(cd "$(dirname "$0")/.." && pwd)
say() { echo "[deploy_engine] $*" >&2; }
# A commit not on saga main is not deployed (#230); a dry run touches no host and ships nothing.
[ -n "$DRY" ] || python3 -I "$REPO/tools/fresh_station.py" saga-main || exit 2

# Every host action goes through rsh (a command) and put (a file to ~/PATH on the host).
# --dry-run writes them down instead.
if [ -n "$DRY" ]; then
  mkdir -p "$DRY/files" "$DRY/units"
  DRY=$(cd "$DRY" && pwd)
  : > "$DRY/install.list"
  : > "$DRY/remote.sh"
fi
rsh() {  # COMMAND (stdin goes with it)
  if [ -n "$DRY" ]; then
    printf '%s\n' "$1" >> "$DRY/remote.sh"
    cat > /dev/null
  else
    ssh -o BatchMode=yes "$HOST" "$1"
  fi
}
put() {  # LOCAL PATH  (PATH relative to the host's home; replaced whole, so a running binary is safe)
  if [ -n "$DRY" ]; then
    mkdir -p "$DRY/files/$(dirname "$2")"
    /bin/cp "$1" "$DRY/files/$2"
    echo "$1 -> $HOST:$2" >> "$DRY/install.list"
  else
    scp -q -o BatchMode=yes "$1" "$HOST:$2.new"
    ssh -o BatchMode=yes "$HOST" "mv -f ~/$2.new ~/$2"
  fi
}

BIN=greybeard-ale/bin
cmake -S "$REPO" -B "$REPO/build" -DCMAKE_BUILD_TYPE=Release >/dev/null
nice -n 10 cmake --build "$REPO/build" --target ale-engine -j"${GALE_JOBS:-2}" >/dev/null
SHA=$(git -C "$REPO" rev-parse --short HEAD)
say "copying ale-engine ($SHA) to $HOST"
rsh 'mkdir -p ~/greybeard-ale/bin ~/greybeard-ale/local/overflow' </dev/null
put "$REPO/build/ale-engine" "$BIN/ale-engine"
rsh "echo $SHA > ~/$BIN/ALE_ENGINE_COMMIT" </dev/null
[ "$START" = 1 ] || exit 0

# Units are files in ~/.config/systemd/user, enabled, so they come back after a
# reboot (lingering is on). A transient unit of the same name from an older deploy
# is stopped first.
unit() {  # NAME CONTENT
  [ -z "$DRY" ] || printf '%s\n' "$2" > "$DRY/units/$1"
  rsh "mkdir -p ~/.config/systemd/user && systemctl --user stop $1 2>/dev/null; \
    systemctl --user reset-failed $1 2>/dev/null; cat > ~/.config/systemd/user/$1" <<<"$2"
}
say "install order: Gangleri's scanner stopped first; this engine and Gangleri change together (docs/decode-routing.md)"
say "starting unit ale-engine on $HOST, 127.0.0.1:$PORT, the overflow engine (overflow decode only)"
# Nice 19 and idle I/O: the RSP2 overflow must not starve gale-rx on munin (Alex,
# 2026-11-26; the priority.conf drop-in on munin says the same and may stay).
unit ale-engine.service "[Unit]
Description=greybeard-ale overflow engine (ALE words from the station's channel audio; results go back)

[Service]
ExecStart=/bin/sh -c 'exec %h/$BIN/ale-engine --listen 127.0.0.1:$PORT --status %h/greybeard-ale/local/engine_status.json --captures %h/greybeard-ale/local/overflow --tag remote --return-files > /dev/null'
Restart=on-failure
RestartSec=10
Nice=19
IOSchedulingClass=idle

[Install]
WantedBy=default.target"
rsh "systemctl --user daemon-reload && systemctl --user enable -q --now ale-engine && \
  sleep 1 && systemctl --user is-active ale-engine && ss -ltn | grep -F 127.0.0.1:$PORT" </dev/null
say "stopping and disabling ale-verdict-pending on $HOST, if an older deploy left it (no modem verdicts there)"
rsh "systemctl --user disable --now ale-verdict-pending.service 2>/dev/null; \
  systemctl --user reset-failed ale-verdict-pending.service 2>/dev/null; true" </dev/null

# The LQA database and the health check are the station's (Gangleri's) now: stopped and
# disabled here. Their data is moved by scripts/migrate_munin_records.sh.
say "stopping and disabling ale-lqa and ale-health.timer on $HOST (they run on Gangleri)"
rsh "systemctl --user disable --now ale-lqa.service ale-health.timer 2>/dev/null; \
  systemctl --user reset-failed ale-lqa.service ale-health.service 2>/dev/null; true" </dev/null
