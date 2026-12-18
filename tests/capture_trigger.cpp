// SPDX-License-Identifier: GPL-3.0-or-later
// Run DataCapture over 8 kHz WAV files and report what would be captured.
//   capture_trigger [--voice] OUTDIR FILE.wav ...
// Prints, per file, the captures started (trigger and length). Used to tune the
// voice and data triggers against real captures and synthetic signals.
#include "data_capture.h"

#include <cstdio>
#include <cstring>
#include <dirent.h>
#include <string>
#include <vector>

int main(int argc, char** argv) {
    bool voice = false;
    int i = 1;
    if (i < argc && !std::strcmp(argv[i], "--voice")) { voice = true; ++i; }
    if (argc - i < 2) { std::fprintf(stderr, "usage: capture_trigger [--voice] OUTDIR FILE.wav ...\n"); return 2; }
    std::string out = argv[i++];
    for (; i < argc; ++i) {
        FILE* f = std::fopen(argv[i], "rb");
        if (!f) continue;
        std::fseek(f, 44, SEEK_SET);
        std::vector<int16_t> x;
        int16_t b[4096];
        size_t n;
        while ((n = std::fread(b, 2, 4096, f)) > 0) x.insert(x.end(), b, b + n);
        std::fclose(f);
        int before = 0;
        if (DIR* d = opendir(out.c_str())) { while (readdir(d)) ++before; closedir(d); }
        {
            gale::DataCapture dc;
            if (voice) dc.enable_voice();
            for (size_t k = 0; k < x.size(); k += 160)
                dc.push(&x[k], std::min<size_t>(160, x.size() - k), k, 0, out, "t", "", false);
        }
        int after = 0;
        if (DIR* d = opendir(out.c_str())) { while (readdir(d)) ++after; closedir(d); }
        std::printf("%s: %.1f s, %d capture file(s)\n", argv[i], x.size() / 8000.0, after - before);
    }
}
