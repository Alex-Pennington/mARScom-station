#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
#
# Build the RTL-SDR scanner on x86-64 Debian 11 or Ubuntu 20.04.
# Needs CMake, Make, a C++17 compiler, binutils, and librtlsdr-dev.
# GALE_X86_OUT names an absolute output directory, default .t/x86-scan. ale-rx, the receive-only walk's
# decoder, is built beside ale-scan (issue #172).
set -euo pipefail
export LC_ALL=C

REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
OUT=${GALE_X86_OUT:-$REPO/.t/x86-scan}
CHECK_ONLY=0

fail() { echo "build_x86_scan: $*" >&2; exit 1; }

if [ "$#" -gt 1 ]; then
    echo "usage: tools/build_x86_scan.sh [--check-only]" >&2
    exit 2
fi
case "${1:-}" in
    "") ;;
    --check-only) CHECK_ONLY=1 ;;
    --help|-h) echo "usage: tools/build_x86_scan.sh [--check-only]"; exit 0 ;;
    *) echo "usage: tools/build_x86_scan.sh [--check-only]" >&2; exit 2 ;;
esac
[[ "$OUT" = /* ]] || fail "GALE_X86_OUT must be an absolute path"
OUT=$(realpath -m "$OUT")
case "$OUT/" in
    /tmp/*|/var/tmp/*|/dev/shm/*) fail "GALE_X86_OUT must be outside system temporary directories" ;;
esac
mkdir -p "$OUT/tmp"
export TMPDIR="$OUT/tmp"

check() {
    local binary=$1 header dynamic versions newest resolved
    header=$(readelf -h "$binary") || fail "unable to read the ELF header"
    grep -q 'Machine: *Advanced Micro Devices X86-64' <<<"$header" || fail "expected an x86-64 ELF"
    dynamic=$(readelf -d "$binary") || fail "unable to read the ELF dependencies"
    grep -q 'NEEDED.*\[librtlsdr\.so\.0\]' <<<"$dynamic" || fail "the scanner must link librtlsdr.so.0"
    if grep -qE 'NEEDED.*\[(libstdc\+\+|libgcc_s)\.' <<<"$dynamic"; then
        fail "the C++ and GCC runtimes must be linked statically"
    fi
    versions=$(readelf --version-info "$binary") || fail "unable to read ELF symbol versions"
    newest=$(sed -nE 's/.*Name: GLIBC_([0-9.]+) .*/\1/p' <<<"$versions" | sort -Vu | tail -1)
    if [ -z "$newest" ] || [ "$(printf '%s\n' "$newest" 2.31 | sort -V | tail -1)" != 2.31 ]; then
        fail "build on Debian 11 or Ubuntu 20.04 (expected glibc 2.31 or earlier, found ${newest:-unknown})"
    fi
    resolved=$(/lib64/ld-linux-x86-64.so.2 --list "$binary" 2>&1) || fail "loader check failed: $resolved"
    grep -q 'librtlsdr.so.0 => /' <<<"$resolved" || fail "the target runtime did not resolve librtlsdr"
    echo "build_x86_scan: x86-64, highest required symbol version GLIBC_$newest, librtlsdr.so.0 resolved"
}

if [ "$CHECK_ONLY" = 1 ]; then
    check "$OUT/ale-scan"
    exit 0
fi

[ "$(uname -m)" = x86_64 ] || fail "this build requires an x86-64 build host"
cmake -S "$REPO" -B "$OUT/build" -DCMAKE_BUILD_TYPE=Release \
    -DGALE_SDRPLAY=OFF -DGALE_REPLAY_ONLY=OFF -DGALE_RTLSDR=ON \
    -DGALE_REQUIRE_RTLSDR=ON -DBUILD_TESTING=OFF \
    '-DCMAKE_EXE_LINKER_FLAGS=-static-libgcc -static-libstdc++'
cmake --build "$OUT/build" --parallel "$(nproc)" --target ale-scan ale-rx
check "$OUT/build/ale-scan"
install -m 0755 "$OUT/build/ale-scan" "$OUT/ale-scan"
install -m 0755 "$OUT/build/ale-rx" "$OUT/ale-rx"  # the receive-only walk's decoder (issue #172)
