// SPDX-License-Identifier: GPL-3.0-or-later
// The counter timebase in ClockFix: a WWV fix is "stream sample num_ref was at UTC
// utc_ref"; later blocks are timed by counting samples, whatever the host stamped them.
//   g++ -std=c++17 -Isrc -Ithird_party/openALE/include tests/clock_count_test.cpp build/libopenale_rx.a -lpthread -o build/clock_count_test && build/clock_count_test
#include "scan_common.h"

#include <cmath>
#include <cstdio>

static int fails = 0;
static void near(const char* what, double got, double want, double tol) {
    if (std::fabs(got - want) > tol) {
        std::printf("FAIL %s: got %.9f, want %.9f\n", what, got, want);
        ++fails;
    }
}

int main() {
    const double rate = 8e6;
    gale::ClockFix f;
    f.valid = true;
    f.offset_s = -0.030;  // host offset at the fix
    f.t_unix = 1000.0;
    f.count_valid = true;
    f.num_ref = 5'000'000'000ull;  // past 2^32: the count is 64-bit
    f.utc_ref = 2000.0;

    // One hour of samples later, with no rate error: exactly 3600 s on.
    const uint64_t n1 = f.num_ref + static_cast<uint64_t>(3600 * rate);
    near("utc_of, 0 ppm", f.utc_of(n1, rate), 5600.0, 1e-9);
    // A sample before the reference counts backwards.
    near("utc_of, before the reference", f.utc_of(f.num_ref - 8000, rate), 2000.0 - 0.001, 1e-9);
    // +1 ppm: an hour of samples spans 3.6 ms more.
    f.count_ppm = 1.0;
    near("utc_of, +1 ppm", f.utc_of(n1, rate), 5600.0036, 1e-9);

    // The host stamped that block 80 ms late (delivery delay): the offset handed on makes
    // host stamp + offset equal the counter's UTC, whatever the host said.
    gale::ClockFix c = f.for_block(5600.0836, n1, rate);
    near("for_block, host late by 80 ms", 5600.0836 + c.offset_s, 5600.0036, 1e-9);
    near("for_block carries no drift", c.drift, 0.0, 0.0);

    // Without a counter fix it falls back to the host offset carried by drift.
    f.count_valid = false;
    f.drift = 1e-6;
    c = f.for_block(1000.0 + 3600, n1, rate);
    near("for_block, host fallback", c.offset_s, -0.030 + 0.0036, 1e-12);

    // A fix that is not valid stays not valid.
    gale::ClockFix none;
    none.count_valid = true;
    near("no fix: offset untouched", none.for_block(10.0, 1, rate).offset_s, 0.0, 0.0);

    std::printf(fails ? "%d FAILED\n" : "clock count: all passed\n", fails);
    return fails ? 1 : 0;
}
