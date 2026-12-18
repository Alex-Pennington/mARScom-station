// SPDX-License-Identifier: GPL-3.0-or-later
//
// LiveReplaySource — a test source that behaves as the RSP2 does towards a slow reader.
//
// The file is "received" on the wall clock: every read first queues the samples that are
// due by now, in callback-sized blocks, into the same SampleQueue the RSP2 source uses,
// with the same bounds (MAX_STORED_S of real samples, MAX_QUEUE_S in all). A reader that
// stalls therefore meets what it meets on air: its oldest real samples become zero fill,
// and fill past the queue's bound is skipped (gap_before). Nothing else differs from
// ReplaySource: one CS16 file per tuner frequency, on one timeline.
//
// GALE_REPLAY_LOSE=START:SECONDS[,START:SECONDS...]: the radio loses those spans of the
// file (seconds from its start): they arrive as zero fill, as a USB loss the RSP2's counter
// sizes does.
//
// GALE_READER_TRACE=FILE: one line per read, "wall num n filled skipped_total queued", for
// measuring how fast the reader drains the radio (tests/capture_continuity_test.py).

#pragma once

#include "iq_source.h"
#include "rsp2_stream.h"

#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <ctime>
#include <map>
#include <string>
#include <thread>
#include <vector>

namespace gale {

class LiveReplaySource : public IqSource {
public:
    static constexpr double MAX_STORED_S = 2.0;   // as sdrplay_source.cpp: rate_ * 2
    static constexpr double MAX_QUEUE_S = 10.0;   // as sdrplay_source.cpp: MAX_FILL_S
    static constexpr unsigned CB = 1344;          // the RSP2's callback block

    LiveReplaySource(std::map<long long, std::string> files, double t0) : files_(std::move(files)), t0_(t0) {
        if (const char* p = std::getenv("GALE_READER_TRACE")) trace_ = std::fopen(p, "w");
        if (const char* p = std::getenv("GALE_REPLAY_LOSE")) {
            std::string v(p);
            for (size_t i = 0; i < v.size();) {
                size_t e = v.find(',', i);
                if (e == std::string::npos) e = v.size();
                std::string t = v.substr(i, e - i);
                size_t c = t.find(':');
                if (c != std::string::npos) lose_.emplace_back(std::atof(t.c_str()), std::atof(t.c_str() + c + 1));
                i = e + 1;
            }
        }
    }
    ~LiveReplaySource() override {
        close();
        if (trace_) std::fclose(trace_);
    }

    bool open(double rate_hz, double, std::string&) override {
        rate_ = rate_hz;
        start_ = std::chrono::steady_clock::now();
        return true;
    }
    bool tune(double center_hz, std::string& err, int = 0) override {
        auto it = files_.find(static_cast<long long>(center_hz + 0.5));
        if (it == files_.end()) {
            err = "no replay file for " + std::to_string(static_cast<long long>(center_hz)) + " Hz";
            return false;
        }
        if (f_) std::fclose(f_);
        f_ = std::fopen(it->second.c_str(), "rb");
        if (!f_) { err = it->second + ": cannot open"; return false; }
        produce();
        q_.clear();  // a retune drops what was queued, as the RSP2 source does
        if (std::fseek(f_, static_cast<long>(made_ * 4), SEEK_SET) != 0) { err = "seek failed"; return false; }
        return true;
    }
    bool read(IqBlock& b, size_t n) override {
        if (!f_) return false;
        for (;;) {
            produce();
            if (q_.samples() >= n || (eof_ && q_.samples() > 0)) break;
            if (eof_) return false;
            std::this_thread::sleep_for(std::chrono::microseconds(500));
        }
        b.gap_before = gap_;
        b.count_reset = false;
        gap_ = false;
        q_.read(b, n, t0_, rate_);
        if (trace_)
            std::fprintf(trace_, "%.6f %llu %zu %zu %llu %zu\n", wall(), static_cast<unsigned long long>(b.num),
                         b.iq.size() / 2, b.filled, static_cast<unsigned long long>(q_.skipped()), q_.samples());
        return true;
    }
    bool time_of(uint64_t num, double& t) override {
        t = t0_ + static_cast<double>(num) / rate_;
        return true;
    }
    void close() override {
        if (f_) std::fclose(f_);
        f_ = nullptr;
    }
    std::string name() const override { return "replay (live, radio queue)"; }

private:
    static double wall() {
        timespec ts;
        clock_gettime(CLOCK_REALTIME, &ts);
        return ts.tv_sec + ts.tv_nsec / 1e9;
    }
    // Queue every callback block due by now, bounding after each one as the callback does.
    void produce() {
        const double el = std::chrono::duration<double>(std::chrono::steady_clock::now() - start_).count();
        const uint64_t due = static_cast<uint64_t>(el * rate_);
        std::vector<int16_t> buf(2 * CB);
        std::vector<short> xi(CB), xq(CB);
        while (!eof_ && made_ + CB <= due) {
            size_t got = f_ ? std::fread(buf.data(), 4, CB, f_) : 0;
            if (got == 0) { eof_ = true; break; }
            for (size_t i = 0; i < got; ++i) xi[i] = buf[2 * i], xq[i] = buf[2 * i + 1];
            // Runs of real samples and of lost ones (fill).
            for (size_t i = 0; i < got;) {
                const bool lost = lost_at(made_ + i);
                size_t j = i + 1;
                while (j < got && lost_at(made_ + j) == lost) ++j;
                if (lost) q_.push_fill(j - i, made_ + i);
                else q_.push(xi.data() + i, xq.data() + i, static_cast<unsigned>(j - i), made_ + i);
                i = j;
            }
            made_ += got;
            if (q_.bound(static_cast<size_t>(rate_ * MAX_STORED_S), static_cast<size_t>(rate_ * MAX_QUEUE_S))) gap_ = true;
            if (got < CB) { eof_ = true; break; }
        }
    }

    bool lost_at(uint64_t k) const {
        const double t = static_cast<double>(k) / rate_;
        for (auto& l : lose_)
            if (t >= l.first && t < l.first + l.second) return true;
        return false;
    }

    std::vector<std::pair<double, double>> lose_;
    std::map<long long, std::string> files_;
    double t0_, rate_ = 0;
    FILE* f_ = nullptr;
    FILE* trace_ = nullptr;
    SampleQueue q_;
    uint64_t made_ = 0;
    bool eof_ = false, gap_ = false;
    std::chrono::steady_clock::time_point start_;
};

}  // namespace gale
