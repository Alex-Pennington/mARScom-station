// SPDX-License-Identifier: GPL-3.0-or-later
// Offline decoder cost only. Inputs from receiver_search.py --timing-audio.
// No radio pacing, channelizer, scanner controller, IPC or transmit path.
#include "ale_link.h"
#include "ale_receiver.h"

#include <algorithm>
#include <array>
#include <cstdint>
#include <cstdio>
#include <ctime>
#include <fstream>
#include <stdexcept>
#include <vector>

namespace al = gale::alelink;
constexpr int repeats = 12;
constexpr int duration_ms = 5000;

static int64_t thread_ns() {
    timespec ts{};
    if (clock_gettime(CLOCK_THREAD_CPUTIME_ID, &ts)) throw std::runtime_error("no thread CPU clock");
    return 1000000000LL * ts.tv_sec + ts.tv_nsec;
}

static std::vector<int16_t> read_pcm(const char* path, size_t samples) {
    std::ifstream file(path, std::ios::binary);
    std::vector<int16_t> data(samples);
    if (!file.read(reinterpret_cast<char*>(data.data()), samples * sizeof(int16_t)) || file.peek() != EOF)
        throw std::runtime_error("expected five seconds of signed 16-bit PCM");
    return data;
}

struct Series {
    std::vector<int64_t> runs;
    std::vector<int64_t> blocks;
};

int main(int argc, char** argv) {
    if (argc != 3) return 2;
    const auto channel = read_pcm(argv[1], 40000);
    const auto radio = read_pcm(argv[2], 240000);
    const std::vector<std::vector<double>> grids = {{0}, {0, -60, 60}, gale::default_offsets()};
    std::array<Series, 6> series;
    // Rotate the first configuration each round. Discard one warm-up per grid and receiver.
    for (int rep = -1; rep < repeats; ++rep) {
        for (int j = 0; j < 6; ++j) {
            const int k = (j + rep + 6) % 6;
            const auto& offsets = grids[k % 3];
            const bool scan = k >= 3;
            const int block_ms = scan ? 20 : 10;
            int words = 0;
            gale::AleReceiver local(offsets, 3, [&](const ale::ALEWord&, uint64_t, double) { ++words; });
            al::Rx link(offsets, 3, [&](const al::RxWord& w) { if (w.valid) ++words; });
            al::Decimator dec(6);
            std::vector<int16_t> pcm;
            pcm.reserve(80);
            std::vector<int64_t> costs(duration_ms / block_ms);
            const auto start = thread_ns();
            for (size_t i = 0; i < costs.size(); ++i) {
                const auto before = thread_ns();
                if (scan) {
                    local.push(channel.data() + i * 160, 160);
                } else {
                    pcm.clear();
                    dec.process(radio.data() + i * 480, 480, pcm);
                    if (pcm.size() != 80) return 3;
                    link.push(pcm.data(), pcm.size(), (i + 1) * block_ms);
                }
                costs[i] = thread_ns() - before;
            }
            const auto total = thread_ns() - start;
            if (words != 4) throw std::runtime_error("missing or extra word on the clean control");
            if (rep < 0) continue;
            auto& s = series[k];
            s.runs.push_back(total);
            s.blocks.insert(s.blocks.end(), costs.begin(), costs.end());
        }
    }
    std::puts("receiver,branches,runs,blocks,median_core_percent,p99_cpu_ms");
    for (size_t k = 0; k < series.size(); ++k) {
        auto& s = series[k];
        std::sort(s.runs.begin(), s.runs.end());
        std::sort(s.blocks.begin(), s.blocks.end());
        const double median = (s.runs[repeats / 2 - 1] + s.runs[repeats / 2]) / 2.;
        const auto p99 = s.blocks[(99 * s.blocks.size() + 99) / 100 - 1];
        std::printf("%s,%zu,%zu,%zu,%.2f,%.3f\n", k < 3 ? "link" : "scan", grids[k % 3].size(),
                    s.runs.size(), s.blocks.size(), median / (duration_ms * 10000.), p99 / 1e6);
    }
}
