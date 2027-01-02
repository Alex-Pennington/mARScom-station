#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
#
# build_pi_scan.sh — ale-scan for a Raspberry Pi OS trixie (arm64) station with an RTL-SDR, cross-built here.
#
#   tools/build_pi_scan.sh [--check-only]
#
# The Raspberry Pi 5 recipe, phoenix_nest_mars src/appliance-core/packaging/raspberry-pi-5.md on
# build/raspberry-pi-5: its toolchain file (linux-aarch64.cmake, read from that branch with git show, never kept
# here) and its configure step, -DCMAKE_TOOLCHAIN_FILE -DCMAKE_SYSROOT -DCMAKE_BUILD_TYPE=Release. Where the recipe
# builds the replay-only scanner for DRAWS (-DGALE_REPLAY_ONLY=ON), this builds the RTL-SDR one:
# -DGALE_SDRPLAY=OFF -DGALE_REQUIRE_RTLSDR=ON. The sysroot is Debian trixie arm64 (tools/pi_sysroot.py: glibc,
# the C++ runtime, librtlsdr, and what they depend on, each file checked against the signed archive).
#
# Then the recipe's checks: readelf -h says AArch64, and the target's loader, run under QEMU user emulation
# (qemu-aarch64 -L SYSROOT, no VM), resolves every shared library ale-scan needs inside the sysroot (ld.so --list:
# no "not found", no missing symbol version), librtlsdr among them. --check-only runs the checks on the last build.
#
# Everything is under OUT (default .t/pi-scan in this checkout; TMPDIR there too), never /tmp: OUT/sysroot,
# OUT/debs (downloads, kept), OUT/build, and OUT/ale-scan, the binary station_char's record scan copies to a
# station, and OUT/ale-rx beside it, the decoder station_char's receive-only walk copies (issue #172).
# Nothing here is committed. Needs: g++-aarch64-linux-gnu, qemu-user, cmake, gpgv, dpkg-deb,
# debian-archive-keyring.
#
# Environment: GALE_PI_OUT (OUT), GALE_PHOENIX (the phoenix_nest_mars checkout, default ~/phoenix_nest_mars),
# GALE_PHOENIX_REF (default origin/build/raspberry-pi-5).
#
# Exit: 0 built and checked; 1 a step or a check failed; 2 bad use.
set -euo pipefail

REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
OUT=${GALE_PI_OUT:-$REPO/.t/pi-scan}
PHOENIX=${GALE_PHOENIX:-$HOME/phoenix_nest_mars}
PHOENIX_REF=${GALE_PHOENIX_REF:-origin/build/raspberry-pi-5}
TOOLCHAIN_PATH=src/appliance-core/packaging/linux-aarch64.cmake

check_only=0
case "${1:-}" in
    "") ;;
    --check-only) check_only=1 ;;
    -h|--help) sed -n '3,30p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "build_pi_scan: unknown argument $1" >&2; exit 2 ;;
esac
case "$OUT" in
    /*) ;;
    *) echo "build_pi_scan: GALE_PI_OUT must be an absolute path" >&2; exit 2 ;;
esac
case "$OUT/" in
    /tmp/*|/var/tmp/*|/dev/shm/*) echo "build_pi_scan: $OUT: never under /tmp, /var/tmp or /dev/shm" >&2; exit 2 ;;
esac

SYSROOT=$OUT/sysroot
BUILD=$OUT/build
BIN=$OUT/ale-scan
LOADER=$SYSROOT/lib/ld-linux-aarch64.so.1
mkdir -p "$OUT/tmp"
export TMPDIR=$OUT/tmp

fail() { echo "build_pi_scan: $*" >&2; exit 1; }

check_one() {
    local bin=$1
    [ -f "$bin" ] || fail "no $bin: build it first"
    [ -e "$LOADER" ] || fail "no target loader in $SYSROOT"
    local machine libs
    machine=$(readelf -h "$bin" | sed -n 's/^ *Machine: *//p')
    echo "build_pi_scan: $(basename "$bin"): readelf -h: Machine: $machine"
    [ "$machine" = "AArch64" ] || fail "$bin is not AArch64"
    command -v qemu-aarch64 >/dev/null || fail "no qemu-aarch64 (apt install qemu-user)"
    # The target's own loader lists what it binds: every library from the sysroot, every version found.
    if ! libs=$(qemu-aarch64 -L "$SYSROOT" "$LOADER" --list "$bin" 2>&1); then
        echo "$libs" >&2
        fail "the target loader could not resolve $bin's libraries in the sysroot"
    fi
    echo "$libs" | sed 's/^/build_pi_scan: loader: /'
    if echo "$libs" | grep -q -e "not found" -e "version .* not found"; then
        fail "a library or symbol version is missing from the sysroot"
    fi
    if [ "$bin" = "$BIN" ]; then
        echo "$libs" | grep -q "librtlsdr\.so" || fail "$bin does not link librtlsdr"
    fi
    local need
    need=$(readelf -d "$bin" | sed -n 's/.*(NEEDED).*\[\(.*\)\]/\1/p' | tr '\n' ' ')
    echo "build_pi_scan: NEEDED: $need"
    for n in $need; do
        echo "$libs" | grep -q "$n" || fail "the loader did not list $n"
    done
    echo "build_pi_scan: ok: $bin is AArch64 and its libraries resolve in the trixie sysroot"
}

# ale-scan, and ale-rx when it was built beside it (the receive-only walk copies both, issue #172).
check() {
    check_one "$BIN"
    if [ -f "$OUT/ale-rx" ]; then
        check_one "$OUT/ale-rx"
    fi
}

if [ "$check_only" = 1 ]; then
    check
    exit 0
fi

command -v aarch64-linux-gnu-g++ >/dev/null || fail "no aarch64-linux-gnu-g++ (apt install g++-aarch64-linux-gnu)"
mkdir -p "$OUT"
git -C "$PHOENIX" show "$PHOENIX_REF:$TOOLCHAIN_PATH" > "$OUT/linux-aarch64.cmake" \
    || fail "cannot read $TOOLCHAIN_PATH at $PHOENIX_REF in $PHOENIX"
echo "build_pi_scan: toolchain: $PHOENIX_REF:$TOOLCHAIN_PATH ($(git -C "$PHOENIX" rev-parse --short "$PHOENIX_REF"))"

python3 -I "$REPO/tools/pi_sysroot.py" --out "$SYSROOT" --cache "$OUT/debs" || fail "the sysroot was not made"

# The recipe's configure(), for this checkout, with the RTL-SDR on and the SDRplay API off. A fresh build dir:
# the recipe asks for one when the toolchain or sysroot changes, and the sysroot was just remade.
rm -rf "$BUILD"
cmake -S "$REPO" -B "$BUILD" \
    -DCMAKE_TOOLCHAIN_FILE="$OUT/linux-aarch64.cmake" -DCMAKE_SYSROOT="$SYSROOT" \
    -DCMAKE_BUILD_TYPE=Release -DGALE_SDRPLAY=OFF -DGALE_REQUIRE_RTLSDR=ON -DBUILD_TESTING=OFF \
    || fail "configure failed"
cmake --build "$BUILD" --parallel "$(nproc)" --target ale-scan ale-rx || fail "the build failed"
/bin/cp -f "$BUILD/ale-scan" "$BIN"
/bin/cp -f "$BUILD/ale-rx" "$OUT/ale-rx"  # the receive-only walk's decoder (issue #172)
check
