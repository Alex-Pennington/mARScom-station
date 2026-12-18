// SPDX-License-Identifier: GPL-3.0-or-later
// The RSP2 stream's counter and queue, off-air (src/rsp2_stream.h). Under load the API
// counter reads one ring lap (3072 blocks, 4128768 samples at 1344 per block) ahead or
// behind and then right again, while the blocks arrive on time; some blocks are old ring
// slots delivered again. Replays the counter of the 2026-11-22 burst on Gangleri
// (tests/data/rsp2_lap_burst_20261122.txt), then synthetic cases.
//   g++ -std=c++17 -O2 -Isrc tests/rsp2_stream_test.cpp -o build/rsp2_stream_test && build/rsp2_stream_test
#include "rsp2_stream.h"

#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <random>
#include <string>
#include <vector>

static int fails = 0;
#define CHECK(what, cond)                                                   \
    do {                                                                    \
        if (!(cond)) {                                                      \
            std::printf("FAIL %s (%s:%d)\n", what, __FILE__, __LINE__);     \
            ++fails;                                                        \
        }                                                                   \
    } while (0)

static const double RATE = 8e6;
static const unsigned N = 1344;                       // samples per API block at 8 MS/s
static const uint32_t L = 3072 * N;                   // one ring lap: 4128768
static const uint32_t MAX_FILL = static_cast<uint32_t>(RATE * 10);

// Feeds blocks to a counter and a queue as the stream callback does, with a reader that
// takes exactly as many samples as the radio delivers in real time. A block's samples
// are a function of the true sample index they hold.
struct Sim {
    gale::Rsp2Counter c{MAX_FILL};
    gale::SampleQueue q;
    uint64_t truth = 0;  // true sample index of the next new block
    uint64_t num0 = 0;
    bool have0 = false;
    uint64_t rebases = 0, lost = 0, overlap = 0, skipped = 0, filled_read = 0, stale = 0, misnumbered = 0;
    std::vector<short> xi = std::vector<short>(N), xq = std::vector<short>(N);

    // A block whose API counter reads raw, holding the samples at true index idx.
    gale::CounterStep block(uint32_t raw, uint64_t idx, uint64_t want_index) {
        for (unsigned i = 0; i < N; ++i) {
            xi[i] = static_cast<short>(((idx + i) * 2654435761ull) >> 13);
            xq[i] = static_cast<short>((idx + i) * 40503ull);
        }
        const gale::CounterStep s = c.feed(raw, N, false, true, gale::block_hash(xi.data(), xq.data(), N));
        if (!have0) num0 = s.num - want_index, have0 = true;
        if (s.rebased) ++rebases;
        if (s.num - num0 != want_index) ++misnumbered;  // the count must stay the true one
        lost += s.lost;
        overlap += s.overlap;
        if (s.lost) q.push_fill(s.lost, s.num - s.lost);
        if (s.overlap < N) {
            if (s.stale) {
                ++stale;
                q.push_fill(N - s.overlap, s.num + s.overlap);
            } else {
                q.push(xi.data() + s.overlap, xq.data() + s.overlap, N - s.overlap, s.num + s.overlap);
            }
        }
        skipped += q.bound(static_cast<size_t>(RATE * 2), static_cast<size_t>(RATE * 10));
        gale::IqBlock b;
        if (q.samples() >= N) {
            q.read(b, N, 0.0, RATE);
            filled_read += b.filled;
        }
        return s;
    }
    // A new block at the true index, its counter read `lap` laps off.
    gale::CounterStep next(int lap) {
        const uint64_t i = truth;
        truth += N;
        return block(static_cast<uint32_t>(i + static_cast<int64_t>(lap) * L), i, i);
    }
};

static std::string fixture_path() {
    std::string f = __FILE__;
    const size_t slash = f.find_last_of('/');
    return (slash == std::string::npos ? std::string(".") : f.substr(0, slash)) + "/data/rsp2_lap_burst_20261122.txt";
}

int main() {
    // 1. The on-air burst, replayed: 13.6 min of the counter as the API gave it,
    //    20000 lap misreads each way. No restart, the count ends where the counter does,
    //    and only the few small real losses are filled.
    {
        const std::string path = fixture_path();
        FILE* f = std::fopen(path.c_str(), "r");
        CHECK("replay: fixture readable", f != nullptr);
        if (f) {
            gale::Rsp2Counter c(MAX_FILL);
            char line[128];
            uint32_t raw = 0;
            int64_t advance = 0;  // the counter's own advance, laps included
            uint64_t blocks = 0, rebases = 0, lost = 0, overlap = 0, laps = 0, num0 = 0, last_num = 0;
            int last_lap = 0;
            bool started = false;
            auto feed = [&](uint32_t r) {
                gale::CounterStep s = c.feed(r, N, false, true);
                if (!blocks) num0 = s.num;
                ++blocks;
                rebases += s.rebased;
                lost += s.lost;
                overlap += s.overlap;
                laps += s.lap != 0;
                last_lap = s.lap;
                last_num = s.num;
            };
            while (std::fgets(line, sizeof line, f)) {
                if (line[0] == '#') continue;
                if (!started) {
                    raw = static_cast<uint32_t>(std::strtoul(line + 6, nullptr, 10));
                    feed(raw);
                    started = true;
                    continue;
                }
                char* e = nullptr;
                const unsigned long k = std::strtoul(line, &e, 10);
                while (*e == ' ') ++e;
                const int64_t d = *e == 'F' ? static_cast<int64_t>(L) : *e == 'B' ? -static_cast<int64_t>(L)
                                                                                    : std::strtoll(e, nullptr, 10);
                for (unsigned long j = 1; j < k; ++j) feed(raw += N);
                raw += N;
                raw = static_cast<uint32_t>(raw + d);
                advance += static_cast<int64_t>(k) * N + d;
                feed(raw);
            }
            std::fclose(f);
            // The counter ends one lap ahead of where it read before the burst, and stays
            // there. The arrival times say which reading is right: through the burst,
            // blocks read in the counter's old frame arrived 0.513-0.522 s later against
            // their numbers than blocks read a lap ahead, and the samples (new under a
            // repeated counter, 332867 blocks) were on time. So no lap of samples was
            // lost: the count stays in the old frame, the counter less one lap.
            CHECK("replay: ends a lap ahead", last_lap == 1);
            CHECK("replay: count on the counter less the lap", static_cast<int64_t>(last_num - num0) == advance - L);
            CHECK("replay: no count restart", rebases == 0);
            CHECK("replay: lap misreads numbered", laps >= 40000);
            // Small real losses (336-1008 samples) are filled; a misread a lap and a few
            // hundred samples off fills and then overlaps by as much.
            CHECK("replay: fill under 50 ms in all", lost < RATE / 20);
            CHECK("replay: fill and overlap net under 10 ms", lost - overlap < RATE / 100 || overlap - lost < RATE / 100);
            std::printf("replay, %llu blocks (%.0f s): %llu lap misreads, %llu restarts, %.2f ms filled, %.2f ms overlap\n",
                        static_cast<unsigned long long>(blocks), blocks * N / RATE, static_cast<unsigned long long>(laps),
                        static_cast<unsigned long long>(rebases), lost / RATE * 1e3, overlap / RATE * 1e3);
        }
    }

    // 2. Lap misreads in any order, with new samples: single blocks, runs, ahead and
    //    behind back to back (the order the offset rule could not follow). Every block
    //    keeps its true number; nothing is filled, nothing restarts.
    {
        Sim s;
        std::mt19937 rng(7);
        int lap = 0;
        for (int k = 0; k < 200000; ++k) {
            if (rng() % 200 == 0) lap = static_cast<int>(rng() % 3) - 1;
            s.next(lap);
        }
        CHECK("lap misreads: count true", s.misnumbered == 0);
        CHECK("lap misreads: nothing filled or dropped", s.lost == 0 && s.overlap == 0 && s.filled_read == 0);
        CHECK("lap misreads: no restart", s.rebases == 0);
        CHECK("lap misreads: repeated counters carried new samples", s.c.fresh() > 0 && s.stale == 0);
    }

    // 3. A 29 s misread behind, then right again (the one that lost the epoch on air).
    {
        Sim s;
        for (int k = 0; k < 1000; ++k) s.next(0);
        for (int k = 0; k < static_cast<int>(29 * RATE / N); ++k) s.next(-1);
        for (int k = 0; k < 1000; ++k) s.next(0);
        CHECK("29 s misread: count true, no restart", s.misnumbered == 0 && s.rebases == 0 && s.lost == 0);
    }

    // 4. Re-delivered ring slots: blocks whose counter reads a lap behind and whose
    //    samples are the old slot's. Found by their samples, passed on as fill in their
    //    place, the count true.
    {
        Sim s;
        uint64_t redelivered = 0;
        for (int k = 0; k < 4000; ++k) s.next(0);
        for (int rep = 0; rep < 50; ++rep) {
            for (int k = 0; k < 20; ++k) {
                const uint64_t i = s.truth;
                s.truth += N;
                s.block(static_cast<uint32_t>(i - L), i - L, i);  // the old slot, again
                ++redelivered;
            }
            for (int k = 0; k < 4000; ++k) s.next(0);
        }
        CHECK("stale slots: every one found", s.stale == redelivered && s.c.fresh() == 0);
        CHECK("stale slots: passed on as fill", s.filled_read >= (redelivered - 1) * N);
        CHECK("stale slots: count true, no restart, no loss", s.misnumbered == 0 && s.rebases == 0 && s.lost == 0);
    }

    // 5. A misread a lap and 672 samples ahead, then right again: as on air (+4129440 then
    //    -4129440). The 672 are filled and then dropped as overlap: net nothing, count true.
    {
        Sim s;
        for (int k = 0; k < 100; ++k) s.next(0);
        const uint64_t i = s.truth;
        s.truth += N;
        s.block(static_cast<uint32_t>(i + L + 672), i, i + 672);
        for (int k = 0; k < 100; ++k) s.next(0);
        CHECK("lap + 672: filled and overlapped by as much", s.lost == 672 && s.overlap == 672);
        CHECK("lap + 672: count true after it", s.misnumbered == 0 && s.rebases == 0);
    }

    // 6. A real small loss (1008 samples, as on air): filled once it holds.
    {
        Sim s;
        for (int k = 0; k < 100; ++k) s.next(0);
        s.truth += 1008;
        for (int k = 0; k < 100; ++k) s.next(0);
        CHECK("small loss: filled", s.lost == 1008 && s.rebases == 0 && s.misnumbered == 1);
    }

    // 7. A counter restart from above 2^31 without the reset flag reads as a forward jump
    //    past the fill limit: the count restarts once. A 20 s loss: the same, nothing filled.
    //    A step back that is not a lap: a restart.
    {
        gale::Rsp2Counter c(MAX_FILL);
        uint32_t t = 3000000000u;
        for (int k = 0; k < 10; ++k, t += N) c.feed(t, N, false, true);
        int rebased = 0;
        for (uint32_t r = 0; r < 10 * N; r += N) rebased += c.feed(r, N, false, true).rebased;
        CHECK("restart from above 2^31: count restarts once", rebased == 1);

        gale::Rsp2Counter d(MAX_FILL);
        t = 0;
        for (int k = 0; k < 10; ++k, t += N) d.feed(t, N, false, true);
        t += static_cast<uint32_t>(RATE * 20);
        rebased = 0;
        uint64_t lost = 0;
        for (int k = 0; k < 5; ++k, t += N) {
            gale::CounterStep s = d.feed(t, N, false, true);
            rebased += s.rebased;
            lost += s.lost;
        }
        CHECK("20 s loss: count restarts, nothing filled", rebased == 1 && lost == 0);

        gale::Rsp2Counter e(MAX_FILL);
        t = 50000000;
        for (int k = 0; k < 10; ++k, t += N) e.feed(t, N, false, true);
        t -= 1000000;
        rebased = 0;
        for (int k = 0; k < 5; ++k, t += N) rebased += e.feed(t, N, false, true).rebased;
        CHECK("step back by no lap: count restarts once", rebased == 1);

        // Two laps ahead is no misread (only one lap is seen on air): a real loss, filled.
        gale::Rsp2Counter g(MAX_FILL);
        t = 0;
        for (int k = 0; k < 10; ++k, t += N) g.feed(t, N, false, true);
        t += 2 * L;
        lost = 0;
        for (int k = 0; k < 5; ++k, t += N) lost += g.feed(t, N, false, true).lost;
        CHECK("two laps: a loss", lost == 2 * L);
    }

    // 8. The 32-bit counter wraps, with misreads across the wrap: the count runs on.
    {
        Sim s;
        s.truth = (1ull << 32) - 2000ull * N;
        int lap = 0;
        for (int k = 0; k < 4000; ++k) {
            if (k % 300 == 0) lap = lap ? 0 : (k % 600 ? 1 : -1);
            s.next(lap);
        }
        CHECK("wrap with misreads: count true", s.misnumbered == 0 && s.rebases == 0 && s.lost == 0);
    }

    // 9. An API reset restarts the count.
    {
        gale::Rsp2Counter c;
        for (uint32_t k = 0; k < 10; ++k) c.feed(1000000 + k * N, N, false, true);
        gale::CounterStep s = c.feed(0, N, true, true);
        CHECK("API reset: the count restarts", s.rebased && s.num == 1000000ull + 10 * N);
    }

    // 10. A retune, with the counter misread on the first block after it: count true.
    for (int lap = -1; lap <= 1; ++lap) {
        gale::Rsp2Counter c(MAX_FILL);
        uint32_t t = 0;
        for (int k = 0; k < 10; ++k, t += N) c.feed(t, N, false, true);
        c.retune();
        t += 5 * N;  // dropped while retuning
        gale::CounterStep s = c.feed(t + static_cast<uint32_t>(lap * static_cast<int64_t>(L)), N, false, false);
        CHECK("retune with misread: count true", !s.rebased && s.num == t);
    }

    // 11. The queue: a reader that falls behind on fill never gets more than 10 s behind,
    //     and the numbers it reads stay exact.
    {
        gale::SampleQueue q;
        const unsigned per = 8000;
        std::vector<short> xi(per, 1), xq(per, 1);
        uint64_t num = 0, max_q = 0, skipped = 0;
        gale::IqBlock b;
        for (int sec = 0; sec < 60; ++sec) {
            q.push_fill(4000000, num);
            num += 4000000;
            for (int k = 0; k < 1000; ++k, num += per) {
                q.push(xi.data(), xq.data(), per, num);
                skipped += q.bound(static_cast<size_t>(RATE * 2), static_cast<size_t>(RATE * 10));
                max_q = std::max<uint64_t>(max_q, q.samples());
                q.read(b, per, 0.0, RATE);
            }
        }
        CHECK("queue: bounded at 10 s, fill included", max_q <= static_cast<uint64_t>(RATE * 10) + per);
        CHECK("queue: the excess fill is skipped", skipped > 0);
        CHECK("queue: real samples beyond 2 s become fill", q.stored() <= static_cast<size_t>(RATE * 2));
        CHECK("queue: the last block read is numbered on the radio's count", b.num + per + q.samples() == num);
    }

    if (fails) {
        std::printf("%d check(s) failed\n", fails);
        return 1;
    }
    std::printf("all passed\n");
    return 0;
}
