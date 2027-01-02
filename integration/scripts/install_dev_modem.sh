#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
#
# Install gale-tx and the 110A modem's tools on saga, for dev and test work (Physical).
#
#   scripts/install_dev_modem.sh
#
# Installs gale-tx (tools/gale_tx.py, docs/gale-tx.md) as ~/.local/lib/greybeard-ale/gale_tx.py
# (a stable path, not a worktree) with a link ~/.local/bin/gale-tx, and builds the modem's
# m110a_rx and m110a_tx in $LIB/m110a-build/bin/: gale-tx's Harris modes run m110a_tx there, and
# tools/m110a_check.py and tests/test_gale_term.py read m110a_rx there. It also builds
# $LIB/m110a_tx_file (tools/m110a_tx/build.sh, gale-tx's standard modes) from the same modem tree
# and build directory, so the installed tools never mix modem versions. It writes no unit and
# starts nothing. A station gets gale-tx and the modem from its own installers
# (scripts/install_rx_sched.sh, scripts/install_gale_term.sh), never from this one.
set -euo pipefail
while [ $# -gt 0 ]; do
  case $1 in
    -h|--help) sed -n '3,/^set -euo/{/^set -euo/d;s/^# \{0,1\}//;p}' "$0"; exit 0 ;;
    *) echo "unknown argument $1 (see --help)" >&2; exit 2 ;;
  esac
done
REPO=$(cd "$(dirname "$0")/.." && pwd)
LIB=$HOME/.local/lib/greybeard-ale
mkdir -p "$LIB"
install -m 755 "$REPO/tools/gale_tx.py" "$LIB/gale_tx.py"
mkdir -p "$HOME/.local/bin"
ln -sfn "$LIB/gale_tx.py" "$HOME/.local/bin/gale-tx"
# m110a_rx, m110a_tx and m110a_tx_file from this repo's third_party/m110-modem (imported from
# pennington_m110a_demod; third_party/m110-modem/IMPORTED.md), built out of tree in $LIB/m110a-build:
# the source is read from the checkout this script is in, and nothing is fetched or checked
# out. M110A_REPO=DIR builds DIR as it stands instead.
#   M110A_REPO   build this modem tree as is, in place of third_party/m110-modem
#   M110A_JOBS   build jobs (default 2)
SRC=${M110A_REPO:-$REPO/third_party/m110-modem}
if [ -f "$SRC/CMakeLists.txt" ]; then
  BUILD=$LIB/m110a-build
  # A build dir configured from another source tree is reconfigured from scratch.
  if [ -f "$BUILD/CMakeCache.txt" ] && \
     ! grep -qx "CMAKE_HOME_DIRECTORY:INTERNAL=$SRC" "$BUILD/CMakeCache.txt"; then
    /bin/rm -rf "$BUILD/CMakeCache.txt" "$BUILD/CMakeFiles"
  fi
  cmake -S "$SRC" -B "$BUILD" -DCMAKE_BUILD_TYPE=Release >/dev/null
  nice -n 10 cmake --build "$BUILD" -j"${M110A_JOBS:-2}" --target m110a_rx m110a_tx >/dev/null
  M110A_BUILD=$BUILD M110A_JOBS=${M110A_JOBS:-2} "$REPO/tools/m110a_tx/build.sh" "$SRC" "$LIB" >/dev/null
  echo "m110a_rx, m110a_tx: $BUILD/bin/, m110a_tx_file: $LIB/, built from $SRC" \
       "(greybeard-ale $(git -C "$REPO" rev-parse --short HEAD 2>/dev/null || echo unknown))"
else
  echo "no modem tree at $SRC: gale-tx has no 600H/1200H transmitter," \
       "and m110a_rx and m110a_tx_file are not rebuilt"
fi
