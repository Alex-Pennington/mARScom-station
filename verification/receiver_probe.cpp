// SPDX-License-Identifier: GPL-3.0-or-later
// Offline instrumentation for receiver_replay.py. No controller or TX path.
// Keep Channel's inputs and 20 ms blocks aligned with ale_scan.cpp. Expose
// ale-link's Rx callback time in sample time, not its diagnostic wall clock.
#include "ale_link.h"
#include "ale_receiver.h"
#include "channelizer.h"
#include "scan_cue.h"

#include <fstream>
#include <iostream>

namespace al = gale::alelink;

static void report(const al::RxWord& w) {
    if (!w.valid) return;
    const auto word = (unsigned(w.type) << 21) | w.payload;
    std::printf("%06x %.0f %.0f %u\n", word, w.t_end, w.offset_hz, unsigned(w.fec));
}

int main(int argc, char** argv) {
    if (argc == 4 && std::string(argv[1]) == "link48") {
        std::vector<double> offsets;
        if (!gale::parse_offsets(argv[3], offsets)) return 2;
        std::ifstream in(argv[2], std::ios::binary);
        if (!in) return 2;
        al::Rx rx(offsets, 3, report);
        al::Decimator dec(6);
        std::printf("delay %.9f\n", dec.delay_ms() / 1000);
        std::vector<int16_t> raw(480), pcm;
        size_t samples = 0;
        while (in.read(reinterpret_cast<char*>(raw.data()), 2 * raw.size())) {
            pcm.clear();
            dec.process(raw.data(), raw.size(), pcm);
            if (pcm.size() != 80) return 3;
            samples += pcm.size();
            rx.push(pcm.data(), pcm.size(), samples / 8.0);
        }
        return in.eof() && !in.gcount() && samples ? 0 : 3;
    }
    if (argc == 3 && std::string(argv[1]) == "cues") {
        gale::cue::Ring cues;
        gale::cue::Cue cue;
        std::string line;
        while (std::getline(std::cin, line))
            if (gale::cue::call_to_own(line, {argv[2]}, cue)) cues.add(cue);
        uint64_t seq = 0;
        const auto rows = cues.after(0, seq);
        std::cout << seq << " " << rows.size();
        for (const auto& item : rows) std::cout << " " << item.khz;
        std::cout << "\n";
        return 0;
    }
    if (argc != 5) return 2;
    std::ifstream in(argv[1], std::ios::binary);
    std::ofstream out(argv[2], std::ios::binary);
    if (!in || !out) return 2;

    constexpr int rate = 80000, block = rate / 50;
    gale::Channel channel(rate, 5000000, std::stoi(argv[3]));
    std::vector<double> offsets;
    if (!gale::parse_offsets(argv[4], offsets)) return 2;
    al::Rx rx(offsets, 3, report);
    std::printf("delay %.9f\n", channel.delay_in() / rate);
    std::vector<int16_t> raw(2 * block), pcm;
    std::vector<gale::cf> iq(block);
    size_t samples = 0;
    while (in.read(reinterpret_cast<char*>(raw.data()), 2 * raw.size())) {
        for (size_t i = 0; i < iq.size(); ++i)
            iq[i] = gale::cf(raw[2 * i] / 32768.0f, raw[2 * i + 1] / 32768.0f);
        pcm.clear();
        channel.process(iq.data(), block, pcm);
        if (pcm.size() != 160) return 3;
        out.write(reinterpret_cast<const char*>(pcm.data()), 2 * pcm.size());
        for (size_t i = 0; i < pcm.size(); i += 80) {
            samples += 80;
            rx.push(pcm.data() + i, 80, samples / 8.0);
        }
    }
    out.close();
    return in.eof() && !in.gcount() && samples && out ? 0 : 3;
}
