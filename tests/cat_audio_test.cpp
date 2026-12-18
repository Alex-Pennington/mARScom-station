// SPDX-License-Identifier: GPL-3.0-or-later
//
// ale-scan --source cat-audio (issue #172, route (b)), its parts alone. Run by tests/test_cat_audio.py.
//
//   cat_audio_test sideband
//       The channelizer at 48 kHz with centre = dial, fed as cat-audio feeds it (audio as I, Q = 0). A real
//       signal is two halves, +f and its mirror image -f. Over 300-3300 Hz:
//         * a real tone (I only) comes out at the level of its +f half alone, a complex +f tone of half its
//           amplitude, within 0.5 dB: the image half adds nothing, so it is rejected;
//         * a lower-sideband tone (a complex -f tone) beside an upper-sideband tone comes out at least 60 dB
//           under it.
//   cat_audio_test source HELPER SCRATCH
//       CatAudioSource with --audio-file style test input and a fake CAT helper (HELPER, a script the Python
//       test writes; its config is SCRATCH/fake.json): each tune sends one set and blocks for the answer; the
//       first sample read after it was captured after the answer plus the settle; earlier audio is discarded;
//       I carries the audio and Q is 0.
//   cat_audio_test clock
//       The visit clock (issue #180): visits start on a fixed Td cadence wherever the tune lands inside the slot,
//       so a 10 ms audio hand-over and a 16 ms CAT time cost listen, never cadence; the clock starts again after
//       a held visit, and when a late start would leave under one word (Trw) after the CAT p95 and settle.
//
// Exit 0 when every check passes. Test-only frequencies.

#include "cat_audio_source.h"
#include "channelizer.h"

#include <cmath>
#include <cstdio>
#include <cstdlib>
#include <fstream>
#include <string>
#include <vector>

namespace {

int fails = 0;

void check(bool ok, const std::string& what) {
    std::printf("%s %s\n", ok ? "ok  " : "FAIL", what.c_str());
    if (!ok) ++fails;
}

constexpr double RATE = 48000, DIAL = 7000000;  // made up: any dial

// Power of the channel's 8 kHz audio at f, by correlation over its second half (the AGC and filters settled).
double tone_db(const std::vector<int16_t>& a, double f) {
    const size_t from = a.size() / 2;
    double re = 0, im = 0;
    for (size_t i = from; i < a.size(); ++i) {
        const double ph = 2 * M_PI * f * static_cast<double>(i) / gale::Channel::OUT_RATE;
        re += a[i] * std::cos(ph);
        im -= a[i] * std::sin(ph);
    }
    const double n = static_cast<double>(a.size() - from);
    return 10 * std::log10((re * re + im * im) / (n * n) + 1e-30);
}

// x(n) = sum of (amp, f, real): real = cos only in I (Q = 0); otherwise a complex tone at f (f < 0: lower).
struct Tone {
    double amp, f;
    bool real;
};

std::vector<int16_t> channel_out(const std::vector<Tone>& tones, double secs = 2.0) {
    gale::Channel ch(RATE, DIAL, DIAL);  // cat-audio: centre = dial
    const size_t n = static_cast<size_t>(secs * RATE);
    std::vector<gale::cf> x(n);
    for (size_t i = 0; i < n; ++i) {
        double re = 0, im = 0;
        for (auto& t : tones) {
            const double ph = 2 * M_PI * t.f * static_cast<double>(i) / RATE;
            re += t.amp * std::cos(ph);
            if (!t.real) im += t.amp * std::sin(ph);
        }
        x[i] = gale::cf(static_cast<float>(re), static_cast<float>(im));
    }
    std::vector<int16_t> out;
    for (size_t i = 0; i < n; i += 960) ch.process(x.data() + i, std::min<size_t>(960, n - i), out);
    return out;
}

int sideband() {
    // Two tones a time, so the AGC scales both alike and only their ratio is read.
    const double fs[] = {300, 500, 750, 1250, 1750, 2250, 2500, 3000, 3300};
    for (double f : fs) {
        const double g = f < 1800 ? f + 1000 : f - 1000;  // the reference tone, apart from f
        // A real tone at f (I only), amplitude 0.2: halves of 0.1 at +f and -f. Beside it a complex +g tone of 0.1.
        auto a = channel_out({{0.2, f, true}, {0.1, g, false}});
        const double d = tone_db(a, f) - tone_db(a, g);
        char b[160];
        std::snprintf(b, sizeof b, "a real (I only) tone at %.0f Hz comes out as its +f half alone: %.2f dB from a "
                      "+f tone of half its amplitude", f, d);
        check(std::fabs(d) <= 0.5, b);
        // A lower-sideband tone (complex -f) beside an upper-sideband tone at g.
        auto l = channel_out({{0.1, -f, false}, {0.1, g, false}});
        const double r = tone_db(l, g) - tone_db(l, f);
        std::snprintf(b, sizeof b, "a lower-sideband tone at -%.0f Hz is %.1f dB under an upper-sideband tone (>= 60)", f, r);
        check(r >= 60, b);
    }
    return fails ? 1 : 0;
}

double mono() {
    return std::chrono::duration<double>(std::chrono::steady_clock::now().time_since_epoch()).count();
}

double unix_now() {
    return std::chrono::duration<double>(std::chrono::system_clock::now().time_since_epoch()).count();
}

int source(const std::string& helper, const std::string& scratch) {
    // A ramp on each dial: sample k of the timeline is k % 30000 on D1 and -(k % 30000) on D2, so a sample read
    // names its own place on the timeline and its dial.
    const long long d1 = 7000000, d2 = 10000000;  // made up
    const size_t n = static_cast<size_t>(20 * RATE);
    for (int sign : {1, -1}) {
        std::vector<int16_t> v(n);
        for (size_t k = 0; k < n; ++k) v[k] = static_cast<int16_t>(sign * static_cast<long>(k % 30000));
        std::ofstream f(scratch + (sign > 0 ? "/d1.raw" : "/d2.raw"), std::ios::binary);
        f.write(reinterpret_cast<const char*>(v.data()), static_cast<std::streamsize>(v.size() * 2));
    }
    gale::cat::Options o;
    o.data_file = scratch + "/fake.json";
    o.cat_port = scratch + "/sets.log";
    o.helper = helper;
    o.files = {{d1, scratch + "/d1.raw"}, {d2, scratch + "/d2.raw"}};
    gale::cat::CatAudioSource src(o);
    std::string err;
    check(src.open(RATE, 3, err), "open: the helper's ready line read (" + err + ")");
    check(src.ready().set_only && src.ready().measured && std::fabs(src.ready().after_set_s - 0.1) < 1e-9
              && std::fabs(src.ready().cat_p95_s - 0.05) < 1e-9,
          "ready: set-only, CAT p95 50 ms, settle 100 ms");
    std::vector<double> lead_ms;
    for (int visit = 0; visit < 4; ++visit) {
        const long long dial = visit % 2 ? d2 : d1;
        std::this_thread::sleep_for(std::chrono::milliseconds(150));  // audio arrives that must not be read
        const double before = mono(), before_unix = unix_now();
        const bool ok = src.tune(static_cast<double>(dial), err);
        const double took = mono() - before;
        check(ok, "tune " + std::to_string(visit + 1) + " answered (" + err + ")");
        check(took >= 0.03, "the tune blocked for the helper's 30 ms answer");
        gale::IqBlock b;
        check(src.read(b, 960), "a block read after the tune");
        // The answer came at before + took at the latest; the first sample heard is at least the settle past it.
        const double first_ms = (b.unix_first - (before_unix + took)) * 1e3;
        lead_ms.push_back(first_ms);
        char s[200];
        std::snprintf(s, sizeof s, "visit %d: its first sample was captured %.1f ms after the answer (settle 100 ms)",
                      visit + 1, first_ms);
        check(first_ms >= 100 - 1 && first_ms <= 100 + 40, s);
        bool iq = b.iq.size() == 1920, mine = true;
        for (size_t i = 0; i < b.iq.size() / 2; ++i) {
            iq = iq && b.iq[2 * i + 1] == 0;
            const long want = (visit % 2 ? -1 : 1) * static_cast<long>((b.num + i) % 30000);
            mine = mine && b.iq[2 * i] == want;
        }
        check(iq, "I carries the audio and Q is 0");
        check(mine, "every sample read is the tuned dial's, at its place on the timeline");
        for (int k = 0; k < 10; ++k) check(src.read(b, 960), "the visit reads on");
    }
    check(src.tunes() == 4, "four tunes");
    // The audio starts at the first tune; each later one has 150 ms before it and 30 ms + 100 ms after it to go.
    check(src.discarded() > static_cast<unsigned long long>(3 * 0.25 * RATE),
          "the audio before each answer and its settle was discarded");
    src.close();
    std::ifstream log(scratch + "/sets.log");
    std::vector<std::string> sets;
    for (std::string line; std::getline(log, line);) sets.push_back(line);
    check(sets == std::vector<std::string>{"set " + std::to_string(d1), "set " + std::to_string(d2),
                                           "set " + std::to_string(d1), "set " + std::to_string(d2)},
          "the helper was asked one set a tune, in order, and nothing else");
    return fails ? 1 : 0;
}

// The visit clock, on a made-up monotonic time line (s): Td 500 ms, CAT p95 16 ms, settle 0, as alpha-01.
int clock_test() {
    const double td = 0.5, lead = 0.016, handover = 0.010, cat = 0.016;
    gale::cat::VisitClock c(td, lead);
    double now = 100.0;
    std::vector<double> starts, listens;
    for (int k = 0; k < 120; ++k) {  // a minute of visits, none held
        const double end = c.begin(now, false);
        starts.push_back(now);
        listens.push_back(end - (now + cat));
        now = end + handover;  // the slot's last audio is in hand one hand-over after its capture
    }
    double worst = 0;
    // The first visit starts at its slot; every later one a hand-over into its own, so from the second on the
    // starts are Td apart.
    for (size_t i = 2; i < starts.size(); ++i) worst = std::max(worst, std::fabs(starts[i] - starts[i - 1] - td));
    char b[200];
    std::snprintf(b, sizeof b, "120 visits a minute: from the second, every start %.1f us or less off the 500 ms cadence", worst * 1e6);
    check(worst < 1e-6, b);
    std::snprintf(b, sizeof b, "the minute's 120 visits end %.6f s after the first starts", now - handover - starts[0]);
    check(std::fabs(now - handover - starts[0] - 60.0) < 1e-6, b);
    const double least = *std::min_element(listens.begin() + 1, listens.end());
    std::snprintf(b, sizeof b, "each visit hears Td less the hand-over and CAT: %.1f ms, over one word", least * 1e3);
    check(std::fabs(least - (td - handover - cat)) < 1e-6 && least >= gale::cat::TRW_S, b);
    check(c.restarts() == 1, "the clock started once");

    // A held visit: it ends 1.2 s late, and the next starts its slot where it began.
    now += 1.2;
    double end = c.begin(now, true);
    check(std::fabs(end - (now + td)) < 1e-9 && c.restarts() == 2, "after a held visit the clock starts again");
    now = end + handover;
    end = c.begin(now, false);
    check(std::fabs(c.slot_start() - (end - td)) < 1e-9 && std::fabs(c.slot_start() - (now - handover)) < 1e-9
              && c.restarts() == 2,
          "and keeps the cadence from there");

    // Late by 60 ms: 500 - 60 - 16 = 424 ms still holds a word, so the slot is kept and the listen shrinks.
    now = end + 0.060;
    double e2 = c.begin(now, false);
    check(std::fabs(e2 - (end + td)) < 1e-9 && c.restarts() == 2, "a start 60 ms late keeps its slot");
    // Late by 100 ms: 500 - 100 - 16 = 384 ms, under one word (392 ms): a new slot from now, never a short visit.
    now = e2 + 0.100;
    const double e3 = c.begin(now, false);
    check(std::fabs(e3 - (now + td)) < 1e-9 && c.restarts() == 3, "a start 100 ms late starts the clock again");
    // A visit ended early (an order took it before its slot ran out): the next does not run two slots long.
    now = e3 - 0.2;
    const double e4 = c.begin(now, false);
    check(std::fabs(e4 - (now + td)) < 1e-9 && c.restarts() == 4, "a visit ended early starts the clock again");
    return fails ? 1 : 0;
}

}  // namespace

int main(int argc, char** argv) {
    const std::string what = argc > 1 ? argv[1] : "";
    if (what == "sideband") return sideband();
    if (what == "clock") return clock_test();
    if (what == "source" && argc == 4) return source(argv[2], argv[3]);
    std::fprintf(stderr, "usage: cat_audio_test sideband | clock | source HELPER SCRATCH\n");
    return 2;
}
