// SPDX-License-Identifier: GPL-3.0-or-later
//
// The scanner's cue: a call to this station heard while scanning (MIL-STD-188-141B A.5.5.3.2).
//
// "If JOE reads 'TO JOE' ... the ALE controller shall stop scan". A scanning call carries only the
// first word of the called address, under a TO preamble (A.5.2.5.1, A.5.5.3.1), so the scanner
// knows a call may be for this station from one decoded word: TO with the first word of one of its
// own addresses. It notes each such word here, with its channel and time; the station controller
// asks for them on the control socket ("cues SEQ") and moves a transceiver to the channel, whose
// own ALE controller reads the rest of the call and answers it. The scanner keys nothing.
//
// Pure: no ale-scan types, so tests/control_socket_test.cpp tests it alone.

#pragma once

#include <cstdint>
#include <cstdlib>
#include <deque>
#include <mutex>
#include <string>
#include <vector>

namespace gale::cue {

// The first address word of `addr` as a TO word carries it: three characters, an address shorter
// than three padded with '@' (A.5.2.4.3, stuffing).
inline std::string first_word(const std::string& addr) {
    std::string w = addr.substr(0, 3);
    while (w.size() < 3) w += '@';
    return w;
}

// A string field "KEY":"VALUE" of one word line (ale-scan's word_json, with_service), or "".
inline std::string str_field(const std::string& js, const char* key) {
    const std::string k = std::string("\"") + key + "\":\"";
    auto at = js.find(k);
    if (at == std::string::npos) return "";
    at += k.size();
    auto end = js.find('"', at);
    return end == std::string::npos ? "" : js.substr(at, end - at);
}

// A number field "KEY":N, or `none`.
inline double num_field(const std::string& js, const char* key, double none = -1) {
    const std::string k = std::string("\"") + key + "\":";
    auto at = js.find(k);
    if (at == std::string::npos) return none;
    return std::atof(js.c_str() + at + k.size());
}

struct Cue {
    uint64_t seq = 0;
    double t_unix = 0;   // the word's time on the air (its audio sample's)
    double khz = 0;      // the channel's dial
    long window = 0;     // the plan window it was heard in (as the word line gives it)
    std::string service;
    std::string chars;   // the first address word heard: the station controller checks it again
};

// True, with `out` filled but for its seq, when `line` is a TO word whose characters are the first
// word of one of `own`.
inline bool call_to_own(const std::string& line, const std::vector<std::string>& own, Cue& out) {
    if (own.empty() || str_field(line, "type") != "TO") return false;
    const std::string chars = str_field(line, "chars");
    bool mine = false;
    for (const auto& a : own) mine = mine || (!a.empty() && first_word(a) == chars);
    if (!mine) return false;
    out = Cue{};
    out.t_unix = num_field(line, "unix", 0);
    out.khz = num_field(line, "khz", 0);
    out.window = long(num_field(line, "window", 0));
    out.service = str_field(line, "service");
    out.chars = chars;
    return out.t_unix > 0 && out.khz > 0;
}

// The last cues, each with a sequence number that only grows. Words of one call come many times a
// second; a cue on the channel of the newest one, within `merge_s` of it, only moves that one's time.
class Ring {
public:
    explicit Ring(size_t keep = 32, double merge_s = 2.0) : keep_(keep), merge_s_(merge_s) {}

    void add(Cue c) {
        std::lock_guard<std::mutex> lk(m_);
        if (!q_.empty() && q_.back().khz == c.khz && q_.back().service == c.service &&
            c.t_unix - q_.back().t_unix <= merge_s_ && c.t_unix >= q_.back().t_unix) {
            q_.back().t_unix = c.t_unix;
            q_.back().seq = ++seq_;
            return;
        }
        c.seq = ++seq_;
        q_.push_back(std::move(c));
        while (q_.size() > keep_) q_.pop_front();
    }

    // The cues after `since`, and the newest sequence number.
    std::vector<Cue> after(uint64_t since, uint64_t& newest) const {
        std::lock_guard<std::mutex> lk(m_);
        newest = seq_;
        std::vector<Cue> out;
        for (const auto& c : q_)
            if (c.seq > since) out.push_back(c);
        return out;
    }

private:
    mutable std::mutex m_;
    std::deque<Cue> q_;
    uint64_t seq_ = 0;
    size_t keep_;
    double merge_s_;
};

}  // namespace gale::cue
