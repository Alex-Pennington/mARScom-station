#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
#
# Ship greybeard-ale to Alpha, build it there, and test it offline.
#
#   scripts/deploy_alpha.sh [--host alpha] [--dir greybeard-ale] [--ref HEAD] [--no-test]
#                              [--no-modems | --modems-only]
#
# What it does:
#   1. git archive of REF (default HEAD) from this checkout, without sources/ except
#      ale-core's test vectors, unpacked over ssh into ~/DIR on the host. Nothing else
#      in ~/DIR is touched except build/ and the shipped files. local/ is never sent.
#      A tree without sources/ (the public repo) ships no vectors, and step 4 is skipped.
#   2. cmake Release build with -march=native on the host. ale-scan drives the RSP2
#      only if the SDRplay API is installed there; otherwise it builds replay-only.
#   3. Unless --no-modems: the modem set for the station engine's verdict hook
#      (scripts/ale_engine_station.sh): m110a_rx, m110d_rx and modem_tx_wav built here, and
#      reencode_check.py, all from one export of this repo's third_party/m110-modem at HEAD
#      (scripts/lib_modems.sh). They are shipped together to ~/DIR/bin, each replaced whole,
#      so a running one is safe. MODEM_COMMIT holds the tree hash of third_party/m110-modem
#      that they came from. modem_tx_wav and reencode_check.py are the 110A content check's
#      (tools/content_check.py); without them every decoded 110A burst is UNVERIFIED. The
#      hook itself is ~/DIR/tools/modem_verdict.py, shipped with the tree in step 1, so it
#      runs beside the modules it imports (issue #25). Nothing is built on the host's data
#      store.
#   --modems-only: step 3 alone. Use it on a station whose ~/DIR is a git checkout that
#   moves by bundle: steps 1 and 2 would unpack a tree over the checkout and rebuild the
#   binaries its units run.
#   4. Unless --no-test: scores ale-rx on the 42 vectors (expect 465/475, 0 false)
#      and times ale-multi on synthetic 8 MS/s I/Q to measure channels per core.
#
# Everything on the host runs under nice -n 19, so a live WWV run keeps its CPU.
# What it never does: touch the radio, start or enable sdrplay.service, copy .qrg
# files or plans (CUI), or install packages.
set -euo pipefail

HOST=alpha DIR=greybeard-ale REF=HEAD TEST=1 MODEMS=1 ONLY_MODEMS=0
while [ $# -gt 0 ]; do
  case $1 in
    --host) HOST=$2; shift 2 ;;
    --dir) DIR=$2; shift 2 ;;
    --ref) REF=$2; shift 2 ;;
    --no-test) TEST=0; shift ;;
    --no-modems) MODEMS=0; shift ;;
    --modems-only) ONLY_MODEMS=1 TEST=0; shift ;;
    -h|--help) sed -n '3,33p' "$0"; exit 0 ;;
    *) echo "unknown option $1" >&2; exit 2 ;;
  esac
done

REPO=$(cd "$(dirname "$0")/.." && pwd)
say() { echo "[deploy_alpha] $*" >&2; }
python3 -I "$REPO/tools/fresh_station.py" saga-main --ref "$REF" || exit 2   # a commit not on saga main is not deployed (#230)
SHA=$(git -C "$REPO" rev-parse --short "$REF")
VECTORS=sources/external/wave-owl__ale-core/vectors
HAVE_VECTORS=0
git -C "$REPO" cat-file -e "$REF:$VECTORS" 2>/dev/null && HAVE_VECTORS=1
[ "$ONLY_MODEMS" = 1 ] && [ "$MODEMS" = 0 ] && { say "--modems-only and --no-modems leave nothing to do"; exit 2; }
if [ "$ONLY_MODEMS" = 0 ]; then
files=()
for rel in scripts/ale_scan_alpha.sh scripts/install_rx_root_alpha.sh plans/radios.json; do
  src=$(python3 -I "$REPO/tools/station_files.py" resolve "$rel")
  files+=(-C "${src%/"$rel"}" "$rel")
done
say "shipping $SHA to $HOST:~/$DIR"

git -C "$REPO" archive --format=tar "$REF" -- . ':(exclude)sources' \
  | ssh -o BatchMode=yes "$HOST" "mkdir -p ~/$DIR && tar -x -C ~/$DIR"
tar -cf - "${files[@]}" | ssh -o BatchMode=yes "$HOST" "tar -x -C ~/$DIR"
if [ "$HAVE_VECTORS" = 1 ]; then
  git -C "$REPO" archive --format=tar "$REF" -- "$VECTORS" \
    | ssh -o BatchMode=yes "$HOST" "tar -x -C ~/$DIR"
else
  say "sources/ not present at $SHA: no test vectors shipped"
fi
ssh -o BatchMode=yes "$HOST" "echo $SHA > ~/$DIR/DEPLOYED_COMMIT"

say "building on $HOST"
ssh -o BatchMode=yes "$HOST" "cd ~/$DIR && nice -n 19 cmake -S . -B build -DCMAKE_BUILD_TYPE=Release \
    -DGALE_RTLSDR=OFF -DCMAKE_CXX_FLAGS='-march=native' > build.log 2>&1 && nice -n 19 cmake --build build -j\$(nproc) >> build.log 2>&1 \
    && grep -i 'sdrplay' build.log || true; test -x build/ale-scan && echo built ale-rx ale-multi ale-scan"
fi

if [ "$MODEMS" = 1 ]; then
  DRY=
  . "$REPO/scripts/lib_modems.sh"
  build_modems
  say "copying the modem set (m110a_rx, m110d_rx, modem_tx_wav, reencode_check.py) to $HOST:~/$DIR/bin"
  ssh -o BatchMode=yes "$HOST" "mkdir -p ~/$DIR/bin"
  for f in "$M110A_RX" "$M110D_RX" "$MODEM_TX_WAV" "$REENCODE_CHECK"; do
    n=$(basename "$f")
    scp -q -o BatchMode=yes "$f" "$HOST:$DIR/bin/$n.new"
    ssh -o BatchMode=yes "$HOST" "mv -f ~/$DIR/bin/$n.new ~/$DIR/bin/$n"
  done
  ssh -o BatchMode=yes "$HOST" "echo $MODEM_SHA > ~/$DIR/bin/MODEM_COMMIT"
fi

[ "$TEST" = 1 ] || exit 0
[ "$HAVE_VECTORS" = 1 ] || { say "sources/ not present at $SHA: the vector tests are skipped"; exit 0; }

say "scoring ale-rx on the test vectors"
ssh -o BatchMode=yes "$HOST" "cd ~/$DIR && nice -n 19 python3 -I tests/score_vectors.py build/ale-rx \
    sources/external/wave-owl__ale-core/vectors | tail -3"

say "timing ale-multi: 4 channels, 10 s of synthetic 8 MS/s I/Q"
ssh -o BatchMode=yes "$HOST" "cd ~/$DIR && mkdir -p local && \
    nice -n 19 python3 -I tests/make_iq.py local/bench.cs16 sources/external/wave-owl__ale-core/vectors/call_amd.wav:5357:-30:0.5 --rate 8000000 --center-khz 4900 --secs 10 \
      >/dev/null && \
    nice -n 19 /usr/bin/time -f '%e s wall, %U s cpu for 40 channel-seconds' build/ale-multi --rate 8000000 \
      --center-khz 4900 --offsets 0 --stats-secs 0 --t0 1 5357 4200 5330.5 5371.5 < local/bench.cs16 2>&1 >/dev/null | tail -1; \
    /bin/rm -f local/bench.cs16"
say "done: $HOST:~/$DIR at $SHA"
