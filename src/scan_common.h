// SPDX-License-Identifier: GPL-3.0-or-later
//
// Pieces shared by ale-scan (front end) and ale-engine (decode back end):
// clock fix, word JSON line, time helpers.

#pragma once

#include "ale_receiver.h"

#include <cstdio>
#include <ctime>
#include <string>

namespace gale {

inline double now_unix() {
    timespec ts;
    clock_gettime(CLOCK_REALTIME, &ts);
    return ts.tv_sec + ts.tv_nsec / 1e9;
}

inline std::string utc_string(double unix_s) {
    time_t s = static_cast<time_t>(unix_s);
    struct tm tm;
    gmtime_r(&s, &tm);
    char buf[64];
    int ms = static_cast<int>((unix_s - static_cast<double>(s)) * 1000.0);
    std::snprintf(buf, sizeof buf, "%04d-%02d-%02dT%02d:%02d:%02d.%03dZ", tm.tm_year + 1900,
                  tm.tm_mon + 1, tm.tm_mday, tm.tm_hour, tm.tm_min, tm.tm_sec, ms);
    return buf;
}

// WWV clock correction from wwv_live's CLOCK line: true UTC = host-stamped UTC + offset_s.
struct ClockFix {
    bool valid = false;
    double offset_s = 0, sigma_ms = 0, t_unix = 0;
    int band_khz = 0;
    // Drift of the offset (s per s): the radio TCXO against the host clock, from the
    // last two fixes on one band. Offset at time t = offset_s + drift * (t - t_unix).
    double drift = 0;

    // Counter timebase. The host's arrival times are not a clock: the driver's delivery
    // delay wanders by tens of milliseconds, and the host clock itself by about 25 ms on
    // Wi-Fi NTP. The radio's sample counter is steady (a TCXO), so a WWV fix is kept as
    // "stream sample num_ref was at UTC utc_ref" and later samples are timed by counting.
    // Valid only while the stream that produced it runs unbroken.
    bool count_valid = false;
    uint64_t num_ref = 0;
    double utc_ref = 0;
    double count_ppm = 0;  // sample clock rate error, from two fixes in one stream

    // This fix carried forward to time t.
    ClockFix at(double t) const {
        ClockFix c = *this;
        if (valid) c.offset_s = offset_s + drift * (t - t_unix);
        return c;
    }
    // UTC of stream sample num, by the counter.
    double utc_of(uint64_t num, double rate) const {
        return utc_ref + static_cast<double>(static_cast<int64_t>(num - num_ref)) / rate * (1.0 + count_ppm * 1e-6);
    }
    // This fix as it applies to a block whose first sample is stream sample num and
    // which the host stamped host_t: by the counter when that is valid, else carried
    // forward on the host clock.
    ClockFix for_block(double host_t, uint64_t num, double rate) const {
        ClockFix c = at(host_t);
        if (valid && count_valid) {
            c.offset_s = utc_of(num, rate) - host_t;
            c.drift = 0;
        }
        return c;
    }
};

// Where an ALE word sits: its channel and the visit's timeline.
struct WordPlace {
    double dial_hz;
    size_t window;       // 1-based
    double visit_t0;     // host UTC of the visit's first input sample
    double rate;         // input I/Q rate
    unsigned decim;      // input samples per audio sample
    double delay_in;     // channelizer delay, input samples
    bool gap;            // the visit had a timeline restart
};

// One JSON line (no newline) for a decoded word.
inline std::string word_json(const ale::ALEWord& word, uint64_t s8, double off, const WordPlace& p,
                             const ClockFix& clk, const char* engine) {
    double in = static_cast<double>(s8) * p.decim - p.delay_in;
    if (in < 0) in = 0;
    double unix_s = p.visit_t0 + in / p.rate;  // host clock
    char c[192];
    if (clk.valid) {
        unix_s += clk.offset_s;
        std::snprintf(c, sizeof c, "\"clock\":\"wwv\",\"clock_offset_ms\":%.1f,\"clock_sigma_ms\":%.1f,\"clock_age_s\":%.0f",
                      clk.offset_s * 1e3, clk.sigma_ms, unix_s - clk.t_unix);
    } else {
        std::snprintf(c, sizeof c, "\"clock\":\"host\"");
    }
    char buf[1024];
    std::snprintf(buf, sizeof buf,
                  "{\"utc\":\"%s\",\"unix\":%.3f,%s,\"khz\":%.3f,\"window\":%zu,"
                  "\"type\":\"%s\",\"chars\":\"%s\",\"word\":\"%06x\",\"offset_hz\":%.0f,"
                  "\"fec\":%u,\"votes\":%u,\"sinad\":%.1f,"
                  "\"signal_sinad_score\":%u,\"signal_sinad_valid\":%s,\"engine\":\"%s\"%s}",
                  utc_string(unix_s).c_str(), unix_s, c, p.dial_hz / 1e3, p.window,
                  ale::WordParser::word_type_name(word.type), json_chars(word).c_str(), word24(word), off,
                  word.fec_errors, word.unanimous_votes, word.sinad_db, word.signal_sinad_score,
                  word.signal_sinad_score != 31 ? "true" : "false", engine, p.gap ? ",\"gap\":true" : "");
    return buf;
}

}  // namespace gale
