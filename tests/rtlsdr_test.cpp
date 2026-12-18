// SPDX-License-Identifier: GPL-3.0-or-later
//
// The RTL-SDR source (src/rtlsdr_source.h) off-air: a fake librtlsdr driver, buffers fed
// straight into the source with a fake clock. No dongle and no librtlsdr. Exit 0 when every
// check passes.

#include "rtlsdr_source.h"

#include <algorithm>
#include <atomic>
#include <cmath>
#include <cstdlib>
#include <condition_variable>
#include <cstdio>
#include <mutex>
#include <string>
#include <vector>

using namespace gale;
using namespace gale::rtl;

static int fails = 0, checks = 0;
#define CHECK(c)                                                                  \
    do {                                                                          \
        ++checks;                                                                 \
        if (!(c)) {                                                               \
            ++fails;                                                              \
            std::fprintf(stderr, "FAIL %s:%d: %s\n", __FILE__, __LINE__, #c);     \
        }                                                                         \
    } while (0)

// What the fake was asked, for the checks. Shared with the test, which keeps it after the
// source (which owns the driver) is gone.
struct Calls {
    int tuner = TUNER_R820T;
    uint32_t give_rate = 0;  // the rate the device "takes"; 0: as asked
    bool refuse_gain = false;
    std::vector<int> gains = {0, 9, 14, 27, 37, 77, 87, 125, 144, 157, 166, 197, 207, 229, 254, 280, 297, 328,
                              338, 364, 372, 386, 402, 421, 434, 439, 445, 480, 496};
    int direct = -9, gain = -1, ppm = 0;
    std::vector<uint32_t> freqs;
    bool opened = false, closed = false, cancelled = false;
};

class FakeDriver : public RtlDriver {
public:
    explicit FakeDriver(Calls& c) : c_(c) {}
    bool open(uint32_t, std::string& desc, std::string&) override {
        c_.opened = true;
        desc = "#0 (fake)";
        return true;
    }
    int tuner_type() override { return c_.tuner; }
    bool set_rate(uint32_t rate, uint32_t& actual) override {
        actual = c_.give_rate ? c_.give_rate : rate;
        return true;
    }
    bool set_direct(int mode) override { c_.direct = mode; return true; }
    bool set_ppm(int ppm) override { c_.ppm = ppm; return true; }
    std::vector<int> gains() override { return c_.gains; }
    bool set_gain(int tenths) override {
        if (c_.refuse_gain) return false;
        c_.gain = tenths;
        return true;
    }
    bool set_freq(uint32_t hz) override { c_.freqs.push_back(hz); return true; }
    bool reset_buffer() override { return true; }
    void run(const std::function<void(const uint8_t*, uint32_t)>&, uint32_t, uint32_t) override {
        std::unique_lock<std::mutex> lk(m_);
        cv_.wait(lk, [&] { return stop_ || end_; });
    }
    void cancel() override {
        c_.cancelled = true;
        std::lock_guard<std::mutex> lk(m_);
        stop_ = true;
        cv_.notify_all();
    }
    void close() override { c_.closed = true; }
    void end_stream() {  // the device went away: run() returns by itself
        std::lock_guard<std::mutex> lk(m_);
        end_ = true;
        cv_.notify_all();
    }

private:
    Calls& c_;
    std::mutex m_;
    std::condition_variable cv_;
    bool stop_ = false, end_ = false;
};

static std::vector<uint8_t> buf(size_t n, uint8_t i, uint8_t q) {
    std::vector<uint8_t> b(2 * n);
    for (size_t k = 0; k < n; ++k) {
        b[2 * k] = i;
        b[2 * k + 1] = q;
    }
    return b;
}

static void test_u8_to_cs16() {
    const uint8_t in[] = {0, 255, 127, 128, 128, 128, 1, 254};
    int16_t xi[4], xq[4];
    const unsigned full = u8_to_cs16(in, 4, xi, xq);
    CHECK(xi[0] == -32768 && xq[0] == 32767);  // full scale stays full scale
    CHECK(xi[1] == -129 && xq[1] == 128);      // v * 257 - 32768
    CHECK(xi[2] == 128 && xq[2] == 128);
    CHECK(xi[3] == 1 * 257 - 32768 && xq[3] == 254 * 257 - 32768);
    CHECK(full == 1);  // only the sample with I or Q at 0 or 255
}

static void test_rate_ok() {
    std::string err;
    CHECK(rate_ok(2000000, err));
    CHECK(rate_ok(1000000, err));
    CHECK(rate_ok(2400000, err));
    CHECK(rate_ok(250000, err));
    CHECK(rate_ok(225001, err) && rate_ok(300000, err) && rate_ok(900001, err));
    CHECK(!rate_ok(225000, err));
    CHECK(!rate_ok(300001, err));
    CHECK(!rate_ok(900000, err));
    CHECK(!rate_ok(2400001, err));
    CHECK(!rate_ok(8000000, err));
    CHECK(!rate_ok(1000000.5, err));
    CHECK(err.find("225001..300000 or 900001..2400000") != std::string::npos);
}

static void test_plan_check() {
    std::string err;
    std::vector<std::string> warn;
    // 2 MS/s, 1600 kHz span: a window at 7.1 MHz holding a dial 300 kHz below it.
    std::vector<PlanWindow> w = {{7400000, {7102000}}};
    CHECK(plan_check(2000000, 1600, w, 0, err, warn) && warn.empty());
    // the RSP2's 8 MS/s plans: refused, saying how to make one
    CHECK(!plan_check(8000000, 7000, w, 0, err, warn));
    CHECK(err.find("make an RTL-SDR plan") != std::string::npos);
    // a span wider than the rate
    CHECK(!plan_check(2000000, 2500, w, 0, err, warn));
    CHECK(err.find("wider than the RTL-SDR's span") != std::string::npos);
    // a channel outside its window's span
    std::vector<PlanWindow> far = {{7400000, {6500000}}};
    CHECK(!plan_check(2000000, 1600, far, 0, err, warn));
    CHECK(err.find("outside its 1600 kHz span") != std::string::npos);
    // not a whole multiple of the channel rate
    CHECK(!plan_check(2001000, 1600, w, 0, err, warn));
    // direct sampling above 14.4 MHz: scannable, with a note; not in the tuner's own path
    std::vector<PlanWindow> hi = {{21400000, {21096000}}};
    warn.clear();
    CHECK(plan_check(2000000, 1600, hi, 2, err, warn) && warn.size() == 1);
    warn.clear();
    CHECK(plan_check(2000000, 1600, hi, 0, err, warn) && warn.empty());
    CHECK(plan_check(2000000, 1600, hi, -1, err, warn) && warn.empty());  // auto: not known before open
}

static void test_hf_direct() {
    std::string err;
    CHECK(hf_direct(-1, TUNER_R828D, err) == 0);  // the V4: its own HF path
    CHECK(hf_direct(-1, TUNER_R820T, err) == 2);  // a V3: Q branch
    CHECK(hf_direct(-1, TUNER_E4000, err) == -1 && err.find("--rtl-direct") != std::string::npos);
    CHECK(hf_direct(1, TUNER_R828D, err) == 1);   // as given
    CHECK(hf_direct(0, TUNER_R820T, err) == 0);
}

static void test_open_refusals() {
    {
        Calls c;
        RtlsdrSource s(std::make_unique<FakeDriver>(c), RtlsdrOptions{});
        std::string err;
        CHECK(!s.open(8000000, 7000, err));  // refused before the device is touched
        CHECK(!c.opened);
    }
    {
        Calls c;
        c.give_rate = 1999999;  // the device does not take the rate exactly
        RtlsdrSource s(std::make_unique<FakeDriver>(c), RtlsdrOptions{});
        std::string err;
        CHECK(!s.open(2000000, 1600, err));
        CHECK(err.find("sample times would drift") != std::string::npos);
        s.close();
        CHECK(c.closed);
    }
    {
        Calls c;
        c.tuner = TUNER_FC0012;  // no HF path known: auto refuses
        RtlsdrSource s(std::make_unique<FakeDriver>(c), RtlsdrOptions{});
        std::string err;
        CHECK(!s.open(2000000, 1600, err));
        CHECK(err.find("no HF path") != std::string::npos);
    }
}

static void test_stream_r828d() {
    Calls c;
    c.tuner = TUNER_R828D;
    double now = 1700000000.0;
    RtlsdrOptions o;
    o.gain_db = 30;
    o.ppm = 3;
    auto drv = std::make_unique<FakeDriver>(c);
    RtlsdrSource s(std::move(drv), o, [&now] { return now; });
    std::string err;
    CHECK(s.open(2000000, 1600, err));
    CHECK(s.direct_mode() == 0 && c.direct == 0);  // the V4: no direct sampling
    CHECK(c.gain == 297);                         // 30 dB: the nearest step, 29.7
    CHECK(s.gain_status() == "gain 29.7 dB");
    CHECK(c.ppm == 3);
    // before the first tune nothing passes
    auto b0 = buf(4096, 200, 60);
    s.on_buffer(b0.data(), static_cast<uint32_t>(b0.size()));
    CHECK(s.tune(7400000, err));
    CHECK(c.freqs.back() == 7400000);
    // after the tune: the buffers in flight and the settling are dropped
    const size_t drop = static_cast<size_t>(BUF_NUM) * (BUF_LEN / 2) + static_cast<size_t>(2000000 * SETTLE_S);
    const size_t chunk = 16384;
    size_t fed = 0;
    while (fed < drop + 3 * chunk) {
        now += chunk / 2e6;
        auto b = fed + chunk <= drop ? buf(chunk, 0, 0) : buf(chunk, 130, 120);  // rail only where all dropped
        s.on_buffer(b.data(), static_cast<uint32_t>(b.size()));
        fed += chunk;
    }
    IqBlock blk;
    CHECK(s.read(blk, 1000));
    CHECK(blk.iq.size() == 2000);
    CHECK(blk.iq[0] == 130 * 257 - 32768 && blk.iq[1] == 120 * 257 - 32768);  // no sample from before the drop
    CHECK(blk.num >= drop);  // the stream count runs on through the drop
    CHECK(s.overloads() == 0);  // the dropped samples at the rail do not count
    double t = 0;
    CHECK(s.time_of(blk.num, t) && t > 1700000000.0);
    // samples at the rail count as overloads
    auto rail = buf(100, 255, 128);
    now += 100 / 2e6;
    s.on_buffer(rail.data(), static_cast<uint32_t>(rail.size()));
    CHECK(s.overloads() == 100);
    // lna_extra counts the dongle's own table steps from the starting gain, both ways
    CHECK(s.tune(14400000, err, 1));
    CHECK(c.gain == 280 && s.gain_tenths() == 280);  // 29.7 -> one step down: 28.0
    CHECK(s.tune(14400000, err, -2));
    CHECK(c.gain == 338);                            // two steps up: 33.8
    CHECK(s.tune(14400000, err, 0));
    CHECK(c.gain == 297);
    CHECK(s.tune(14400000, err, 50));  // never below the table
    CHECK(c.gain == 0);
    CHECK(s.tune(14400000, err, -50));  // nor above it
    CHECK(c.gain == 496);
    int lo = 1, hi = -1;
    s.extra_range(lo, hi);
    CHECK(lo == -12 && hi == 16);  // 29.7 is index 16 of 29
    CHECK(s.gain_for(lo) == 496 && s.gain_for(hi) == 0);
    s.close();
    CHECK(c.cancelled && c.closed);
}

static void test_direct_v3() {
    Calls c;
    c.tuner = TUNER_R820T;
    c.refuse_gain = true;  // in direct sampling the tuner's gain does nothing; a refusal is no failure
    RtlsdrSource s(std::make_unique<FakeDriver>(c), RtlsdrOptions{});
    std::string err;
    CHECK(s.open(2000000, 1600, err));
    CHECK(s.direct_mode() == 2 && c.direct == 2);  // auto: Q branch
    CHECK(s.gain_status() == "no tuner gain control");
    CHECK(s.tune(7400000, err, 3));                // and the attenuation steps leave the gain alone
    CHECK(c.gain == -1);
    int lo = 1, hi = 1;
    s.extra_range(lo, hi);
    CHECK(lo == 0 && hi == 0);                     // no gain to step: the rule never moves it
    s.close();
}

static void test_explicit_direct_refuses_gain() {
    Calls c;
    c.tuner = TUNER_R828D;
    c.refuse_gain = true;  // with the tuner in the path, a refused gain is a refusal
    RtlsdrSource s(std::make_unique<FakeDriver>(c), RtlsdrOptions{});
    std::string err;
    CHECK(!s.open(2000000, 1600, err));
    CHECK(err.find("refused the gain") != std::string::npos);
}

static void test_timeline_break() {
    Calls c;
    double now = 1700000000.0;
    RtlsdrSource s(std::make_unique<FakeDriver>(c), RtlsdrOptions{}, [&now] { return now; });
    std::string err;
    CHECK(s.open(1000000, 800, err));
    CHECK(s.tune(7400000, err));
    const size_t chunk = 10000;  // 10 ms at 1 MS/s
    auto feed = [&](int n, double late) {
        for (int k = 0; k < n; ++k) {
            now += chunk / 1e6;
            auto b = buf(chunk, 140, 140);
            const double t = now;
            now += late;  // arrival delayed by `late` from here on (a loss: it stays)
            s.on_buffer(b.data(), static_cast<uint32_t>(b.size()));
            now = t;
        }
    };
    feed(400, 0);  // 4 s on time
    CHECK(s.breaks() == 0);
    // 50 ms of samples lost: every buffer from now on arrives 50 ms later than the count says
    feed(200, 0.050);
    CHECK(s.breaks() >= 1);
    IqBlock blk;
    bool gap = false, reset = false;
    for (int k = 0; k < 50 && s.read(blk, 5000); ++k) {
        gap = gap || blk.gap_before;
        reset = reset || blk.count_reset;
    }
    CHECK(gap && reset);
    s.close();
}

static void test_stream_end() {
    Calls c;
    auto drv = std::make_unique<FakeDriver>(c);
    FakeDriver* d = drv.get();
    RtlsdrSource s(std::move(drv), RtlsdrOptions{});
    std::string err;
    CHECK(s.open(2000000, 1600, err));
    CHECK(s.tune(7400000, err));
    d->end_stream();  // the dongle is pulled
    IqBlock blk;
    CHECK(!s.read(blk, 1000));  // end of input, not a hang
    s.close();
}


// A synthetic 0.5 s visit at 2 MS/s as the dongle delivers it (u8 I/Q), through u8_to_cs16 as the
// source passes it on; rail, peak and rms as ale-scan reads them for a visit.
struct Visit {
    uint64_t rail = 0, samples = 0;
    double peak_db = -99;
    double rms_db = -200;
};
static Visit synth(double noise, double carrier, size_t crash, uint32_t seed) {
    const size_t n = 1000000;
    std::vector<uint8_t> u(2 * n);
    uint32_t x = seed;
    auto rnd = [&] {  // about normal: the sum of four uniforms, unit spread
        double a = 0;
        for (int k = 0; k < 4; ++k) {
            x = x * 1664525u + 1013904223u;
            a += (x >> 8) / 16777216.0 - 0.5;
        }
        return a * 1.732;
    };
    for (size_t i = 0; i < n; ++i) {
        const double ph = 2 * 3.141592653589793 * 0.0371 * static_cast<double>(i);
        double vi = 127.5 + noise * rnd() + carrier * std::cos(ph);
        double vq = 127.5 + noise * rnd() + carrier * std::sin(ph);
        if (i >= 400000 && i < 400000 + crash) vi = (i & 1) ? 255 : 0;  // a static crash: a few samples at the rail
        u[2 * i] = static_cast<uint8_t>(std::min(255.0, std::max(0.0, std::round(vi))));
        u[2 * i + 1] = static_cast<uint8_t>(std::min(255.0, std::max(0.0, std::round(vq))));
    }
    std::vector<int16_t> xi(n), xq(n);
    Visit v;
    v.rail = u8_to_cs16(u.data(), n, xi.data(), xq.data());
    v.samples = n;
    int peak = 0;
    for (size_t i = 0; i < n; ++i) peak = std::max({peak, std::abs(static_cast<int>(xi[i])), std::abs(static_cast<int>(xq[i]))});
    v.peak_db = 20 * std::log10(std::max(peak, 1) / 32768.0);
    std::vector<int16_t> iq(2 * n);  // interleaved, as ale-scan's blocks
    for (size_t i = 0; i < n; ++i) {
        iq[2 * i] = xi[i];
        iq[2 * i + 1] = xq[i];
    }
    v.rms_db = rms_dbfs(sum_squares(iq), iq.size());
    return v;
}

static void test_gain_rule() {
    const int lo = -12, hi = 16;  // the R820T table from 29.7 dB
    // a static crash: 40 samples at the rail in a visit (40 per million), on band noise: never a step down
    {
        GainState g;
        for (int k = 0; k < 20; ++k) {
            Visit v = synth(8, 0, 40, 7 + k);
            CHECK(v.rail >= 20 && v.rail <= 40);
            CHECK(gain_rule(g, v.rail, v.samples, v.rms_db, lo, hi) == 0);
        }
        CHECK(g.extra == 0);
        // the RSP2's rule on the same visit would have stepped down: any sample at the rail
        Visit v = synth(8, 0, 40, 3);
        CHECK(v.rail != 0);
    }
    // a strong carrier into the rail: it steps down, one table step a visit, until the rail clears,
    // then holds (each R820T step is about 1-3 dB; 2 dB here)
    {
        GainState g;
        int downs = 0;
        std::vector<int> trail;
        for (int k = 0; k < 30; ++k) {
            const double a = 160.0 * std::pow(10.0, -2.0 * g.extra / 20.0);
            Visit v = synth(4, a, 0, 11 + k);
            const int st = gain_rule(g, v.rail, v.samples, v.rms_db, lo, hi);
            CHECK(st >= 0);  // never back up while the carrier is near full scale
            downs += st > 0;
            trail.push_back(g.extra);
        }
        CHECK(downs >= 1 && g.extra == downs);
        CHECK(trail[0] == 1);                          // the first visit already stepped down
        CHECK(trail[29] == trail[15] && trail[29] > 0);  // then it settles: no hunting
    }
    // quiet: after an overload took it down 3 steps, it comes back up, one step per GAIN_UP_VISITS
    // quiet visits, and stops at the top of the table
    {
        GainState g;
        g.extra = 3;
        int k = 0;
        for (; k < GAIN_UP_VISITS - 1; ++k) {
            Visit v = synth(2, 0, 0, 101 + k);  // about 2 counts rms: a peak near -24 dBFS
            CHECK(v.rail == 0 && v.rms_db < GAIN_UP_RMS_DBFS);
            CHECK(gain_rule(g, v.rail, v.samples, v.rms_db, -2, hi) == 0);
        }
        Visit v = synth(2, 0, 0, 150);
        CHECK(gain_rule(g, v.rail, v.samples, v.rms_db, -2, hi) == -1 && g.extra == 2);
        for (k = 0; k < 40; ++k) {
            v = synth(2, 0, 0, 200 + k);
            gain_rule(g, v.rail, v.samples, v.rms_db, -2, hi);
        }
        CHECK(g.extra == -2);  // the table's top here
    }
    // band noise at 6 counts rms (about -26.5 dBFS rms, its peak near -15 dBFS): no rail, rms above
    // -30 dBFS: it holds, visit after visit, neither down nor up
    {
        GainState g;
        for (int k = 0; k < 20; ++k) {
            Visit v = synth(6, 0, 0, 400 + k);
            CHECK(v.rail == 0 && v.rms_db > GAIN_UP_RMS_DBFS && v.rms_db < -24 && v.peak_db > -20);
            CHECK(gain_rule(g, v.rail, v.samples, v.rms_db, lo, hi) == 0);
        }
        CHECK(g.extra == 0 && g.quiet == 0);
    }
    // the hold band: no rail, a carrier well above -30 dBFS rms: neither way, and the quiet count restarts
    {
        GainState g;
        g.quiet = GAIN_UP_VISITS - 1;
        Visit v = synth(4, 60, 0, 300);  // a carrier at about -6 dBFS peak
        CHECK(v.rail == 0 && v.rms_db > GAIN_UP_RMS_DBFS);
        CHECK(gain_rule(g, v.rail, v.samples, v.rms_db, lo, hi) == 0 && g.quiet == 0 && g.extra == 0);
        // and the rule never leaves the table
        g.extra = hi;
        CHECK(gain_rule(g, 1000, 1000000, 0.0, lo, hi) == 0 && g.extra == hi);
        CHECK(rms_dbfs(0, 0) == -200.0);
    }
}

int main() {
    test_u8_to_cs16();
    test_rate_ok();
    test_plan_check();
    test_hf_direct();
    test_open_refusals();
    test_stream_r828d();
    test_direct_v3();
    test_explicit_direct_refuses_gain();
    test_timeline_break();
    test_stream_end();
    test_gain_rule();
    std::printf("rtlsdr_test: %d of %d checks passed\n", checks - fails, checks);
    return fails ? 1 : 0;
}
