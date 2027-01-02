#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
#
# The pre-deploy rehearsal of roadmap #18 stage 1, on this host: build the real message core and
# gale-tx's 110A backend, then run tests/test_rehearse_sis.py, which starts the real core, the real
# station controller and the real gale-key against a fake radio and a fake PTT line, and sends one
# message from the core's API to the fake line over STANAG 5066 SIS. That file says what is real,
# what is not, and what each step shows. Nothing here opens a device, installs anything, or
# reaches another host.
#
#   scripts/rehearse_sis.sh --core-repo DIR --core-ref REF [options]
#
#   --core-repo DIR         the core's repository (the one that holds src/appliance-core). Read
#                           only: its tree at --core-ref is taken by git archive
#   --core-ref REF          the commit or branch to build. There is no default
#   --modem-repo DIR        a modem source tree to build as it stands, in place of this repo's
#                           third_party/m110-modem at HEAD (the modem scripts/install_rx_sched.sh
#                           installs). Read only
#   --modem-commit SHA      accepted and unused: the modem is this repo's third_party/m110-modem
#   --sqlite-include DIR    where sqlite3.h is, for a host with no SQLite development package
#   --sqlite-library FILE   the SQLite library to link, with --sqlite-include
#   --report FILE           also write the evidence lines to FILE
#   --build-only[=TARGET]   build both or just appliance-core or m110a_tx_file, then exit
#   --no-build              run with what the last build left
#
# Everything built goes under GALE_REHEARSE_BUILD (default ~/.cache/greybeard-ale/rehearse), one
# directory per commit, and the two programs the test runs are copied to its top: appliance-core
# and m110a_tx_file. The test's own files go under TMPDIR and are removed when it ends.
#
# Exit status: the test's (0 passed; skipped tests also exit 0, and the test's output says so),
# 1 when a build fails, 2 for a bad option.
set -euo pipefail

REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
BUILD=${GALE_REHEARSE_BUILD:-$HOME/.cache/greybeard-ale/rehearse}
CORE_REPO= CORE_REF=
MODEM=
MODEM_COMMIT= SQLITE_INC= SQLITE_LIB= REPORT= NO_BUILD= BUILD_ONLY=

say() { printf '%s\n' "$*"; }
die() { printf '%s\n' "$*" >&2; exit 2; }
need() { [ $# -ge 2 ] || die "$1 needs a value"; }
while [ $# -gt 0 ]; do
  case $1 in
    --core-repo) need "$@"; CORE_REPO=$2; shift 2 ;;
    --core-ref) need "$@"; CORE_REF=$2; shift 2 ;;
    --modem-repo) need "$@"; MODEM=$2; shift 2 ;;
    --modem-commit) need "$@"; MODEM_COMMIT=$2; shift 2 ;;
    --sqlite-include) need "$@"; SQLITE_INC=$2; shift 2 ;;
    --sqlite-library) need "$@"; SQLITE_LIB=$2; shift 2 ;;
    --report) need "$@"; REPORT=$2; shift 2 ;;
    --build-only=appliance-core|--build-only=m110a_tx_file) BUILD_ONLY=${1#*=}; shift ;;
    --build-only) BUILD_ONLY=1; shift ;;
    --no-build) NO_BUILD=1; shift ;;
    -h|--help) sed -n '3,32p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) die "unknown option $1 (try --help)" ;;
  esac
done
[ -z "$SQLITE_INC" ] || [ -n "$SQLITE_LIB" ] || die "--sqlite-include needs --sqlite-library"
[ -z "$SQLITE_LIB" ] || [ -n "$SQLITE_INC" ] || die "--sqlite-library needs --sqlite-include"
[ -z "$BUILD_ONLY" ] || [ -z "$NO_BUILD" ] || die "--build-only conflicts with --no-build"
mkdir -p "$BUILD"

build_core() {
  [ -n "$CORE_REPO" ] || die "--core-repo DIR is needed: the repository that holds src/appliance-core"
  [ -n "$CORE_REF" ] || die "--core-ref REF is needed: the commit or branch of the core to build"
  CORE_SHA=$(git -C "$CORE_REPO" rev-parse --verify --quiet "$CORE_REF^{commit}") \
    || die "$CORE_REF is not a commit in $CORE_REPO"
  # The core: its tree at the commit, by git archive, built out of tree.
  CS=$BUILD/core-src/${CORE_SHA:0:12} CB=$BUILD/core-build/${CORE_SHA:0:12}
  if [ ! -f "$CS/src/appliance-core/CMakeLists.txt" ]; then
    mkdir -p "$CS"
    git -C "$CORE_REPO" archive --format=tar "$CORE_SHA" src/appliance-core | tar -x -C "$CS"
  fi
  say "building the core at ${CORE_SHA:0:12}"
  SQLITE=()
  [ -z "$SQLITE_INC" ] || SQLITE=(-DSQLite3_INCLUDE_DIR="$SQLITE_INC" -DSQLite3_LIBRARY="$SQLITE_LIB")
  cmake -S "$CS/src/appliance-core" -B "$CB" -DCMAKE_BUILD_TYPE=Release "${SQLITE[@]}" > "$BUILD/core-build.log" 2>&1 \
    && cmake --build "$CB" --target appliance-core -j"${GALE_JOBS:-2}" >> "$BUILD/core-build.log" 2>&1 \
    || { say "the core did not build: $BUILD/core-build.log"; exit 1; }
  install -m 755 "$CB/appliance-core" "$BUILD/appliance-core"
}

build_modem() {
  [ -z "$MODEM_COMMIT" ] || say "--modem-commit is unused: the modem is third_party/m110-modem"
  if [ -z "$MODEM" ]; then
    # The modem is this repo's: its tree at HEAD, by git archive. Its id is the git tree hash.
    MODEM_SHA=$(git -C "$REPO" rev-parse --verify --quiet HEAD:third_party/m110-modem) \
      || die "no third_party/m110-modem at HEAD in $REPO (--modem-repo DIR)"
  else
    [ -f "$MODEM/CMakeLists.txt" ] || die "no modem tree at $MODEM (--modem-repo)"
    MODEM_SHA=tree-$(printf %s "$(cd "$MODEM" && pwd)" | cksum | cut -d' ' -f1)
  fi

  # gale-tx's 110A backend, as scripts/install_rx_sched.sh builds it: this tree's source against
  # the modem's library at the one modem commit.
  MB=$BUILD/modem-build/${MODEM_SHA:0:12}
  if [ -n "$MODEM" ]; then
    MS=$(cd "$MODEM" && pwd)
  else
    MS=$BUILD/modem-src/${MODEM_SHA:0:12}
    if [ ! -f "$MS/CMakeLists.txt" ]; then
      mkdir -p "$MS"
      git -C "$REPO" archive --format=tar "HEAD:third_party/m110-modem" | tar -x -C "$MS"
    fi
  fi
  say "building m110a_tx_file at modem ${MODEM_SHA:0:12}"
  cmake -S "$MS" -B "$MB" -DCMAKE_BUILD_TYPE=Release > "$BUILD/modem-build.log" 2>&1 \
    && cmake --build "$MB" --target m110a_modem -j"${GALE_JOBS:-2}" >> "$BUILD/modem-build.log" 2>&1 \
    && g++ -std=c++17 -O2 -D_USE_MATH_DEFINES -I"$MS" -I"$MS/src" "$REPO/tools/m110a_tx/m110a_tx_file.cpp" \
         "$MB/libm110a_modem.a" -lpthread -o "$BUILD/m110a_tx_file.new" >> "$BUILD/modem-build.log" 2>&1 \
    || { say "m110a_tx_file did not build: $BUILD/modem-build.log"; exit 1; }
  mv -f "$BUILD/m110a_tx_file.new" "$BUILD/m110a_tx_file"
}

if [ -z "$NO_BUILD" ]; then
  if [ -z "$BUILD_ONLY" ] || [ -z "${GALE_REHEARSE_CORE:-}" ]; then
    [ "$BUILD_ONLY" = m110a_tx_file ] || build_core
  fi
  if [ -z "$BUILD_ONLY" ] || [ -z "${GALE_M110A_TX_FILE:-}" ]; then
    [ "$BUILD_ONLY" = appliance-core ] || build_modem
  fi
  [ -z "$BUILD_ONLY" ] || exit 0
  say "core ${CORE_SHA:0:12}, modem ${MODEM_SHA:0:12}, this tree $(git -C "$REPO" rev-parse --short=12 HEAD 2>/dev/null || echo unknown)"
fi

export GALE_REHEARSE_CORE=$BUILD/appliance-core GALE_M110A_TX_FILE=$BUILD/m110a_tx_file
[ -z "$REPORT" ] || export GALE_REHEARSE_REPORT=$REPORT
exec python3 -I -m unittest discover -s "$REPO/tests" -p test_rehearse_sis.py -v
