# SPDX-License-Identifier: GPL-3.0-or-later
#
# Sourced by scripts/deploy_engine.sh and scripts/deploy_gangleri.sh: m110a_rx, m110d_rx and
# modem_tx_wav, with the modem's test/rx/reencode_check.py, from the modem source in this repo, third_party/m110-modem (imported from
# pennington_m110a_demod; see third_party/m110-modem/IMPORTED.md), built out of tree under
# REPO/build/ here (never on a host, never on a data store). Saga, munin and Gangleri run
# glibc 2.39 (Ubuntu 24.04 and Mint 22 on it), so the binaries run there as built.
#
#   build_modems    needs REPO and say(); sets M110A_RX, M110D_RX, MODEM_TX_WAV, REENCODE_CHECK
#                   (the 110A content check's two files, tools/content_check.py) and MODEM_SHA,
#                   all from one exported tree. The source is
#                   third_party/m110-modem at this checkout's HEAD, exported with git archive
#                   (no working tree file is read, no checkout is moved). MODEM_SHA is the git
#                   tree hash of that directory (12 hex digits), not a commit: it names the
#                   exact modem source, and it stays the same across greybeard-ale commits that
#                   leave the directory alone, so the exported source and the build are reused.
#                   M110A_JOBS (default 2) build jobs.

build_modems() {
  MODEM_SHA=$(git -C "$REPO" rev-parse --short=12 HEAD:third_party/m110-modem 2>/dev/null) \
    || { say "no third_party/m110-modem at HEAD in $REPO"; exit 1; }
  local src=$REPO/build/m110a-src/$MODEM_SHA bld=$REPO/build/m110a-build
  if [ ! -f "$src/CMakeLists.txt" ]; then
    mkdir -p "$src"
    git -C "$REPO" archive --format=tar "HEAD:third_party/m110-modem" | tar -x -C "$src"
  fi
  if [ -f "$bld/CMakeCache.txt" ] && ! grep -qx "CMAKE_HOME_DIRECTORY:INTERNAL=$src" "$bld/CMakeCache.txt"; then
    /bin/rm -rf "$bld/CMakeCache.txt" "$bld/CMakeFiles"
  fi
  cmake -S "$src" -B "$bld" -DCMAKE_BUILD_TYPE=Release >/dev/null
  nice -n 10 cmake --build "$bld" -j"${M110A_JOBS:-2}" --target m110a_rx m110d_rx modem_tx_wav >/dev/null
  M110A_RX=$bld/bin/m110a_rx M110D_RX=$bld/bin/m110d_rx MODEM_TX_WAV=$bld/bin/modem_tx_wav
  REENCODE_CHECK=$src/test/rx/reencode_check.py
  [ -x "$M110A_RX" ] && [ -x "$M110D_RX" ] && [ -x "$MODEM_TX_WAV" ] \
    || { say "modem build made no m110a_rx/m110d_rx/modem_tx_wav in $bld/bin"; exit 1; }
  [ -f "$REENCODE_CHECK" ] || { say "modem tree $MODEM_SHA has no test/rx/reencode_check.py"; exit 1; }
  say "modems m110a_rx, m110d_rx, modem_tx_wav, reencode_check.py from third_party/m110-modem (tree $MODEM_SHA)"
}
