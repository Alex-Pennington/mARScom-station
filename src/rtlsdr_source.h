// SPDX-License-Identifier: GPL-3.0-or-later
//
// RTL-SDR source for ale-scan (--source rtlsdr), apart from librtlsdr so it runs off-air
// (tests/rtlsdr_test.cpp drives it through a fake driver). The librtlsdr driver is
// src/rtlsdr_source.cpp, built only when librtlsdr is found.
//
//   u8_to_cs16      — the dongle's unsigned 8-bit I/Q to the interface's int16: v * 257 - 32768,
//                     so 0 and 255 land on -32768 and +32767 (full scale stays full scale, and a
//                     CS16 reader's clip count sees what the ADC clipped).
//   RtlTimeline     — UTC of a stream sample from USB arrival times: the least-delayed buffer
//                     over the last 30 s. librtlsdr has no sample counter, so lost samples are
//                     seen only as a lasting step in that timeline (unsized; see below).
//   rate_ok         — the rates the RTL2832U delivers without dropping samples.
//   plan_check      — an ale-scan plan this source can scan.
//   hf_direct       — the direct sampling mode for HF on a tuner (--rtl-direct auto).
//   RtlDriver       — the calls the source makes (librtlsdr, or a test fake).
//   RtlsdrSource    — the IqSource.

#pragma once

#include "iq_source.h"
#include "rsp2_stream.h"  // SampleQueue

#include <algorithm>
#include <atomic>
#include <chrono>
#include <cmath>
#include <condition_variable>
#include <cstdint>
#include <cstdio>
#include <ctime>
#include <deque>
#include <functional>
#include <memory>
#include <mutex>
#include <string>
#include <thread>
#include <utility>
#include <vector>

namespace gale {
namespace rtl {

// The RTL2832U takes 225001..300000 and 900001..3200000 S/s; above 2.4 MS/s it drops
// samples on most hosts, and librtlsdr gives no count of them, so 2.4 MS/s is the top here.
constexpr double RATE_MAX = 2.4e6;
constexpr double RATE_LOW_MIN = 225001, RATE_LOW_MAX = 300000, RATE_HIGH_MIN = 900001;
// Direct sampling digitises the antenna at 28.8 MS/s with no filter in front: above
// 14.4 MHz a channel and its alias at 28.8 MHz minus it reach the same bins.
constexpr double DIRECT_NYQUIST_HZ = 14.4e6;
// The channelizer's output rate: the input rate must be a whole multiple of it.
constexpr double CHANNEL_RATE = 8000;
// USB transfers: 8 of 16384 samples (6.8 ms at 2.4 MS/s each), so a retune drops at most
// about 55 ms of samples still in flight.
constexpr uint32_t BUF_NUM = 8, BUF_LEN = 32768;
// Samples dropped after a retune on top of those in flight: the tuner's PLL settling.
constexpr double SETTLE_S = 0.010;
// ale-scan's per-window gain offset for this source (IqSource::tune lna_extra) counts steps of the
// dongle's own gain table (rtlsdr_get_tuner_gains) below the starting gain: +1 one step down,
// -1 one step up, clamped to the table.
constexpr int GAIN_STEPS_PER_EXTRA = 1;

// The gain rule for an 8-bit dongle, per window visit (gain_rule). The RSP2's rule (a 14-bit ADC
// at a fixed gain into a quiet IF) steps down on any sample at full scale or a peak above -6 dBFS
// and back up only below -30 dBFS: on a live antenna an RTL-SDR's 8 bits touch the rail on a
// static crash and rarely sit below -30 dBFS, so that rule sinks it to its lowest gain.
// Down one step when more than GAIN_RAIL_MAX of the visit's samples are at the rail (the rx
// bench's sdr_overload limit, 100 per million, tools/station_char.py RX_FULL_SCALE_MAX): a
// signal, not a crash. Up one step after GAIN_UP_VISITS visits in a row with no sample at the
// rail and the visit's rms (of I and Q, over full scale) below GAIN_UP_RMS_DBFS, about 4 counts
// of the 8 bits: the rms, not the peak, since a peak follows the noise's tails (6 counts rms
// peaks near -15 dBFS over a visit). Between the two it holds: the hysteresis.
constexpr double GAIN_RAIL_MAX = 1e-4;
constexpr double GAIN_UP_RMS_DBFS = -30.0;
constexpr int GAIN_UP_VISITS = 3;

struct GainState {
    int extra = 0;  // steps below the starting gain (negative: above it)
    int quiet = 0;  // visits in a row that could step up
};

// One visit's verdict: rail samples at the rail out of `samples`, its rms in dBFS; lo..hi the
// extra the table allows (RtlsdrSource::extra_range). Returns +1 (stepped down), -1 (stepped up)
// or 0, and updates g.
inline int gain_rule(GainState& g, uint64_t rail, uint64_t samples, double rms_dbfs, int lo, int hi) {
    const double frac = samples ? static_cast<double>(rail) / static_cast<double>(samples) : 0.0;
    if (frac > GAIN_RAIL_MAX) {
        g.quiet = 0;
        if (g.extra < hi) { ++g.extra; return 1; }
        return 0;
    }
    if (rail == 0 && rms_dbfs < GAIN_UP_RMS_DBFS) {
        if (++g.quiet >= GAIN_UP_VISITS && g.extra > lo) {
            g.quiet = 0;
            --g.extra;
            return -1;
        }
        return 0;
    }
    g.quiet = 0;
    return 0;
}

inline bool rate_ok(double rate, std::string& err) {
    if (!(rate == std::floor(rate)) ||
        !((rate >= RATE_LOW_MIN && rate <= RATE_LOW_MAX) || (rate >= RATE_HIGH_MIN && rate <= RATE_MAX))) {
        char b[200];
        std::snprintf(b, sizeof b,
                      "rate %.0f S/s: an RTL-SDR runs 225001..300000 or 900001..%.0f S/s (whole Hz); "
                      "above %.1f MS/s it drops samples",
                      rate, RATE_MAX, RATE_MAX / 1e6);
        err = b;
        return false;
    }
    return true;
}

// Unsigned 8-bit interleaved I/Q (n samples, 2n bytes) to int16 xi[], xq[]. Returns the
// samples with I or Q at 0 or 255: the ADC at full scale.
inline unsigned u8_to_cs16(const uint8_t* in, size_t n, int16_t* xi, int16_t* xq) {
    unsigned full = 0;
    for (size_t i = 0; i < n; ++i) {
        const uint8_t a = in[2 * i], b = in[2 * i + 1];
        xi[i] = static_cast<int16_t>(static_cast<int>(a) * 257 - 32768);
        xq[i] = static_cast<int16_t>(static_cast<int>(b) * 257 - 32768);
        full += (a == 0 || a == 255 || b == 0 || b == 255) ? 1u : 0u;
    }
    return full;
}

// The stream's timeline. UTC of sample s = t0 + s / rate, where t0 is the least-delayed
// buffer over the last WINDOW_S: arrival minus the samples up to its end (as the RSP2's).
// With no counter from the dongle, lost samples show only as every buffer arriving later
// than t0 says, and staying so: when the least delay over the last STEP_SPAN_S is above
// STEP_S in both halves of it, and the halves agree within STEADY_S (a catch-up after a USB
// stall falls fast across that span; a loss does not), the stream is called broken there.
// The loss is not sized: the caller marks a gap and a count reset, and the timeline re-forms.
class RtlTimeline {
public:
    static constexpr double WINDOW_S = 30.0;
    static constexpr double STEP_S = 0.020;
    static constexpr double STEP_SPAN_S = 1.0;
    static constexpr double STEADY_S = 0.005;

    explicit RtlTimeline(double rate = 2.4e6) : rate_(rate) {}
    void reset(double rate) { rate_ = rate; clear(); }
    void clear() { win_.clear(); recent_.clear(); }
    bool valid() const { return !win_.empty(); }
    double t0() const { return t0_; }

    // A buffer whose last sample is end_num - 1 arrived at `arrival`. True: a loss was seen
    // (the timeline has restarted from this buffer).
    bool feed(double arrival, uint64_t end_num) {
        const double cand = arrival - static_cast<double>(end_num) / rate_;
        bool lost = false;
        if (!win_.empty()) {
            recent_.emplace_back(arrival, cand);
            while (!recent_.empty() && recent_.front().first < arrival - STEP_SPAN_S) recent_.pop_front();
            // Only once the span is covered, and only by buffers after t0's own.
            if (recent_.size() >= 4 && recent_.front().first <= arrival - STEP_SPAN_S * 0.9) {
                const double mid = arrival - STEP_SPAN_S / 2;
                double a = 1e300, b = 1e300;
                for (auto& [t, c] : recent_) {
                    if (t < mid) a = std::min(a, c);
                    else b = std::min(b, c);
                }
                if (a - t0_ > STEP_S && b - t0_ > STEP_S && std::fabs(a - b) < STEADY_S) lost = true;
            }
        }
        if (lost) clear();  // the timeline re-forms from this buffer on
        while (!win_.empty() && win_.back().second >= cand) win_.pop_back();
        win_.emplace_back(arrival, cand);
        while (win_.front().first < arrival - WINDOW_S) win_.pop_front();
        t0_ = win_.front().second;
        return lost;
    }

private:
    double rate_;
    double t0_ = 0;
    std::deque<std::pair<double, double>> win_;     // (arrival, candidate t0), increasing candidates
    std::deque<std::pair<double, double>> recent_;  // (arrival, candidate t0), the last STEP_SPAN_S
};

struct PlanWindow {
    double center_hz;
    std::vector<double> dials_hz;
};

// Can this source scan a plan at `rate` and `bw_khz` (the span its windows were packed into),
// with these windows? Refusals in err; notes (still scannable) in warn. Channel geometry as
// the channelizer's: audio 300..3300 Hz sits at dial + 1800 +- 1500 Hz. direct: the mode in
// use (0, 1, 2), or -1 when not known yet (auto, before the tuner is read): no direct notes.
// A WWV block's rate is ale-scan's own check (any source).
inline bool plan_check(double rate, double bw_khz, const std::vector<PlanWindow>& windows, int direct,
                       std::string& err, std::vector<std::string>& warn) {
    if (!rate_ok(rate, err)) {
        err = "plan " + err + "; make an RTL-SDR plan (tools/qrg_plan.py --rate 2000000 --bw-khz 1600)";
        return false;
    }
    const double ratio = rate / CHANNEL_RATE;
    if (std::fabs(ratio - std::round(ratio)) > 1e-9) {
        err = "plan rate " + std::to_string(static_cast<long long>(rate)) + " S/s is not a whole multiple of 8000";
        return false;
    }
    if (!(bw_khz > 0) || bw_khz * 1e3 > rate) {
        char b[200];
        std::snprintf(b, sizeof b, "plan bw_khz %.0f is wider than the RTL-SDR's span at %.0f S/s (%.0f kHz at most)",
                      bw_khz, rate, rate / 1e3);
        err = b;
        return false;
    }
    for (size_t i = 0; i < windows.size(); ++i) {
        const auto& w = windows[i];
        for (double d : w.dials_hz) {
            if (std::fabs(d + 1800.0 - w.center_hz) + 1500.0 > bw_khz * 500.0) {
                char b[200];
                std::snprintf(b, sizeof b, "window %zu: a channel lies outside its %.0f kHz span", i + 1, bw_khz);
                err = b;
                return false;
            }
        }
        if (direct > 0 && w.center_hz + bw_khz * 500.0 > DIRECT_NYQUIST_HZ) {
            char b[200];
            std::snprintf(b, sizeof b,
                          "window %zu reaches above 14.4 MHz: in direct sampling it shares bins with its alias "
                          "(28.8 MHz minus it), with no filter between them",
                          i + 1);
            warn.push_back(b);
        }
    }
    return true;
}

// librtlsdr's tuner types (enum rtlsdr_tuner), as RtlDriver::tuner_type gives them.
enum Tuner { TUNER_UNKNOWN = 0, TUNER_E4000, TUNER_FC0012, TUNER_FC0013, TUNER_FC2580, TUNER_R820T, TUNER_R828D };

// The direct sampling mode for HF on this tuner, for --rtl-direct auto (-1). An R828D (the
// RTL-SDR Blog V4) reaches HF through its own upconverter: 0. An R820T or R820T2 (a V3 and the
// common dongles) does not, and takes the antenna on the Q branch: 2. Any other has no known
// HF path: -1, and why in err. An explicit mode (0, 1, 2) is used as given.
inline int hf_direct(int asked, int tuner, std::string& err) {
    if (asked >= 0) return asked;
    if (tuner == TUNER_R828D) return 0;
    if (tuner == TUNER_R820T) return 2;
    err = "no HF path is known for this RTL-SDR's tuner (type " + std::to_string(tuner) +
          "): give --rtl-direct 0, 1 or 2";
    return -1;
}

// The calls the source makes. LibRtlDriver (src/rtlsdr_source.cpp) is librtlsdr; the tests
// have a fake. Every call but run() and cancel() comes from the reader's thread.
class RtlDriver {
public:
    virtual ~RtlDriver() = default;
    // Open device `index`; desc: what it is (no serial).
    virtual bool open(uint32_t index, std::string& desc, std::string& err) = 0;
    virtual int tuner_type() = 0;  // enum Tuner
    // Set the rate; actual: the rate the device took.
    virtual bool set_rate(uint32_t rate, uint32_t& actual) = 0;
    virtual bool set_direct(int mode) = 0;  // 0 off, 1 I branch, 2 Q branch
    virtual bool set_ppm(int ppm) = 0;
    virtual std::vector<int> gains() = 0;   // tenths of a dB, ascending
    virtual bool set_gain(int tenths) = 0;  // manual gain mode, RTL AGC off
    virtual bool set_freq(uint32_t hz) = 0;
    virtual bool reset_buffer() = 0;
    // Stream: cb(buf, bytes) for each USB buffer until cancel() (or the device fails).
    // Runs on the source's stream thread; returns when the stream ends.
    virtual void run(const std::function<void(const uint8_t*, uint32_t)>& cb, uint32_t buf_num, uint32_t buf_len) = 0;
    virtual void cancel() = 0;
    virtual void close() = 0;
};

struct RtlsdrOptions {
    uint32_t index = 0;   // device index (librtlsdr's order)
    double gain_db = -1;  // tuner gain, dB, snapped to the nearest the tuner has; -1: its middle step
    int direct = -1;      // direct sampling: -1 auto by the tuner (hf_direct), 0 off (a tuner that reaches
                          // HF: the V4, an upconverter), 1 I branch, 2 Q branch (HF on an R820T dongle, a V3)
    int ppm = 0;          // crystal correction, ppm
};

inline double now_unix_rtl() {
    timespec ts;
    clock_gettime(CLOCK_REALTIME, &ts);
    return ts.tv_sec + ts.tv_nsec / 1e9;
}

// The rms of a block's I and Q samples together, as a sum of squares to add up over a visit.
inline double sum_squares(const std::vector<int16_t>& iq) {
    double s = 0;
    for (int16_t v : iq) s += static_cast<double>(v) * v;
    return s;
}
// That sum over `values` I and Q values, in dBFS (full scale 32768); -200 with none.
inline double rms_dbfs(double sumsq, uint64_t values) {
    if (!values || !(sumsq > 0)) return -200.0;
    return 10 * std::log10(sumsq / static_cast<double>(values) / (32768.0 * 32768.0));
}

// The nearest gain in the table to db (tenths); -1 when db < 0: the middle step.
inline int pick_gain(const std::vector<int>& table, double db) {
    if (table.empty()) return 0;
    if (db < 0) return table[table.size() / 2];
    int best = table[0];
    for (int g : table)
        if (std::fabs(g - db * 10) < std::fabs(best - db * 10)) best = g;
    return best;
}

class RtlsdrSource : public IqSource {
public:
    using Clock = std::function<double()>;
    RtlsdrSource(std::unique_ptr<RtlDriver> drv, RtlsdrOptions o, Clock clock = now_unix_rtl)
        : drv_(std::move(drv)), opt_(o), clock_(std::move(clock)) {}
    ~RtlsdrSource() override { close(); }

    std::string name() const override { return "rtlsdr " + desc_; }

    bool open(double rate_hz, double bw_khz, std::string& err) override {
        if (!rate_ok(rate_hz, err)) return false;
        if (bw_khz * 1e3 > rate_hz) { err = "bandwidth wider than the RTL-SDR's span at this rate"; return false; }
        if (opt_.direct < -1 || opt_.direct > 2) { err = "direct sampling mode is auto, 0, 1 or 2"; return false; }
        if (!drv_->open(opt_.index, desc_, err)) return false;
        opened_ = true;
        direct_ = hf_direct(opt_.direct, drv_->tuner_type(), err);
        if (direct_ < 0) return false;
        uint32_t actual = 0;
        if (!drv_->set_rate(static_cast<uint32_t>(rate_hz), actual)) { err = "the RTL-SDR refused the rate"; return false; }
        if (std::fabs(static_cast<double>(actual) - rate_hz) > 0.5) {
            err = "the RTL-SDR runs at " + std::to_string(actual) + " S/s, not " +
                  std::to_string(static_cast<long long>(rate_hz)) + ": sample times would drift";
            return false;
        }
        if (!drv_->set_direct(direct_)) { err = "the RTL-SDR refused direct sampling mode " + std::to_string(direct_); return false; }
        if (opt_.ppm && !drv_->set_ppm(opt_.ppm)) { err = "the RTL-SDR refused the ppm correction"; return false; }
        gains_ = drv_->gains();
        gain_ = pick_gain(gains_, opt_.gain_db);
        // In direct sampling the tuner is bypassed: its gain does nothing, and some refuse it.
        if (!gains_.empty() && !drv_->set_gain(gain_) && !direct_) { err = "the RTL-SDR refused the gain"; return false; }
        gain_now_ = gain_;
        rate_ = rate_hz;
        tl_.reset(rate_hz);
        if (!drv_->set_freq(10000000) || !drv_->reset_buffer()) { err = "the RTL-SDR did not start"; return false; }
        {
            std::lock_guard<std::mutex> lk(mtx_);
            waiting_tune_ = true;  // nothing passes before the first tune
            dead_ = false;
        }
        thread_ = std::thread([this] {
            drv_->run([this](const uint8_t* b, uint32_t len) { on_buffer(b, len); }, BUF_NUM, BUF_LEN);
            std::lock_guard<std::mutex> lk(mtx_);
            dead_ = true;
            cv_.notify_all();
        });
        return true;
    }

    // The gain, tenths of a dB, for an offset of `extra` steps below the starting gain, in the table.
    int gain_for(int extra) const {
        if (gains_.empty()) return 0;
        const int n = static_cast<int>(gains_.size());
        const int idx = std::min(n - 1, std::max(0, base_index() - extra * GAIN_STEPS_PER_EXTRA));
        return gains_[static_cast<size_t>(idx)];
    }
    // The extra gain_rule may use: lo the table's top (most gain), hi its bottom. 0, 0 with no
    // gain to set (direct sampling bypasses the tuner, or the table is empty).
    void extra_range(int& lo, int& hi) const {
        lo = hi = 0;
        if (direct_ || gains_.empty()) return;
        lo = -((static_cast<int>(gains_.size()) - 1 - base_index()) / GAIN_STEPS_PER_EXTRA);
        hi = base_index() / GAIN_STEPS_PER_EXTRA;
    }
    // The direct sampling mode in use (after open): 0 off, 1 I, 2 Q.
    int direct_mode() const { return direct_; }
    // The gain in use, tenths of a dB (after the last tune's attenuation steps).
    int gain_tenths() const { return gain_now_; }
    std::string gain_status() const {
        if (direct_) return "no tuner gain control";
        char text[32];
        std::snprintf(text, sizeof text, "gain %.1f dB", gain_tenths() / 10.0);
        return text;
    }
    // Samples at full scale so far.
    unsigned overloads() const override { return overloads_.load(); }

    bool tune(double center_hz, std::string& err, int lna_extra = 0) override {
        if (!(center_hz > 0) || center_hz >= 4.29e9) { err = "frequency out of range"; return false; }
        {
            std::lock_guard<std::mutex> lk(mtx_);
            q_.clear();
            waiting_tune_ = true;  // drop everything until the tuner has the new frequency
        }
        if (!drv_->set_freq(static_cast<uint32_t>(std::llround(center_hz)))) {
            err = "retune failed";
            return false;
        }
        if (!direct_ && !gains_.empty()) {
            const int g = gain_for(lna_extra);
            if (g != gain_now_) {
                if (drv_->set_gain(g)) gain_now_ = g;
                else std::fprintf(stderr, "ale-scan: rtlsdr gain %.1f dB refused; staying at %.1f\n", g / 10.0, gain_now_ / 10.0);
            }
        }
        {
            // Then the buffers that may still hold the old frequency, and the settling.
            std::lock_guard<std::mutex> lk(mtx_);
            q_.clear();
            waiting_tune_ = false;
            drop_left_ = static_cast<uint64_t>(BUF_NUM) * (BUF_LEN / 2) + static_cast<uint64_t>(rate_ * SETTLE_S);
        }
        return true;
    }

    bool read(IqBlock& b, size_t n) override {
        std::unique_lock<std::mutex> lk(mtx_);
        if (!cv_.wait_for(lk, std::chrono::seconds(5), [&] { return q_.samples() >= n || dead_; })) dead_ = true;
        if (dead_ && q_.samples() < n) return false;
        b.gap_before = pending_gap_;
        b.count_reset = pending_count_reset_;
        pending_gap_ = pending_count_reset_ = false;
        q_.read(b, n, tl_.t0(), rate_);
        return true;
    }

    bool time_of(uint64_t num, double& t) override {
        std::lock_guard<std::mutex> lk(mtx_);
        if (!tl_.valid()) return false;
        t = tl_.t0() + static_cast<double>(num) / rate_;
        return true;
    }

    // Unsized losses seen so far.
    unsigned breaks() const { return breaks_.load(); }

    void close() override {
        if (thread_.joinable()) {
            drv_->cancel();
            thread_.join();
        }
        if (opened_) drv_->close();
        opened_ = false;
    }

    // One USB buffer (the stream thread). Public for the tests' fake driver only through run().
    void on_buffer(const uint8_t* buf, uint32_t bytes) {
        const size_t n = bytes / 2;
        if (!n) return;
        const double arrival = clock_();
        std::lock_guard<std::mutex> lk(mtx_);
        const uint64_t num = next_num_;
        next_num_ += n;
        if (tl_.feed(arrival, next_num_)) {
            pending_gap_ = pending_count_reset_ = true;
            ++breaks_;
            if (break_notes_++ < 5)
                std::fprintf(stderr, "ale-scan: rtlsdr timeline restart: samples arrived late and stayed late (lost, unsized)\n");
        }
        if (waiting_tune_) return;
        size_t skip = 0;
        if (drop_left_) {
            skip = static_cast<size_t>(std::min<uint64_t>(drop_left_, n));
            drop_left_ -= skip;
            if (skip == n) return;
        }
        const size_t m = n - skip;
        xi_.resize(m);
        xq_.resize(m);
        overloads_ += u8_to_cs16(buf + 2 * skip, m, xi_.data(), xq_.data());
        q_.push(xi_.data(), xq_.data(), static_cast<unsigned>(m), num + skip);
        // As the RSP2's: about 2 s stored, at most MAX_FILL_S queued with fill.
        if (q_.bound(static_cast<size_t>(rate_ * 2), static_cast<size_t>(rate_ * MAX_FILL_S))) pending_gap_ = true;
        cv_.notify_one();
    }

private:
    static constexpr double MAX_FILL_S = 10.0;
    std::unique_ptr<RtlDriver> drv_;
    RtlsdrOptions opt_;
    Clock clock_;
    std::string desc_;
    bool opened_ = false;
    int direct_ = 0;
    double rate_ = 0;
    std::vector<int> gains_;
    int gain_ = 0, gain_now_ = 0;
    int base_index() const {
        return static_cast<int>(std::find(gains_.begin(), gains_.end(), gain_) - gains_.begin());
    }
    std::thread thread_;

    std::mutex mtx_;
    std::condition_variable cv_;
    SampleQueue q_;
    RtlTimeline tl_;
    uint64_t next_num_ = 0;   // stream number of the next sample to arrive
    uint64_t drop_left_ = 0;  // samples still to drop after a retune
    bool waiting_tune_ = true, pending_gap_ = false, pending_count_reset_ = false, dead_ = false;
    std::vector<int16_t> xi_, xq_;
    std::atomic<unsigned> overloads_{0}, breaks_{0};
    int break_notes_ = 0;
};

}  // namespace rtl

#ifdef GALE_HAVE_RTLSDR
std::unique_ptr<IqSource> make_rtlsdr_source(const rtl::RtlsdrOptions& o);
#endif

}  // namespace gale
