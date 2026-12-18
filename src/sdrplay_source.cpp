// SPDX-License-Identifier: GPL-3.0-or-later
//
// SDRplay source for ale-scan and rsp2-record, through the SDRplay API 3.x: an RSP2, or an RSPdx
// or RSPdxR2. One path; what differs by model (the inputs, the LNA states) is src/sdr_model.h.
//
// The stream callback copies samples into a queue with their arrival time.
// tune() changes Tuner_Frf and drops every sample until the API reports
// rfChanged, plus a short settle, so a block never mixes two frequencies.
// Sample loss is seen from firstSampleNum jumps and marked on the next block.

#include "iq_source.h"
#include "rsp2_stream.h"

#include <sdrplay_api.h>

#include <algorithm>
#include <atomic>
#include <chrono>
#include <condition_variable>
#include <cmath>
#include <cstdlib>
#include <cstring>
#include <ctime>
#include <deque>
#include <mutex>

// src/sdr_model.h carries the API's own numbers so the tests build without it; the build checks them here.
static_assert(SDRPLAY_RSP2_ID == 2 && SDRPLAY_RSPdx_ID == 4 && SDRPLAY_RSPdxR2_ID == 7, "sdr::model_of_hw");
static_assert(RSPII_NUM_LNA_STATES == 9 && RSPII_NUM_LNA_STATES_AMPORT == 5, "sdr::lna_max, RSP2");
static_assert(RSPDX_NUM_LNA_STATES_AMPORT2_0_12 == 19 && RSPDX_NUM_LNA_STATES_AMPORT2_12_50 == 20 &&
                  RSPDX_NUM_LNA_STATES_AMPORT2_50_60 == 25 && RSPDX_NUM_LNA_STATES_VHF_BAND3 == 27 &&
                  RSPDX_NUM_LNA_STATES == 28 && RSPDX_NUM_LNA_STATES_420MHZ == 21 && RSPDX_NUM_LNA_STATES_LBAND == 19,
              "sdr::lna_max, RSPdx");

namespace gale {
namespace {

double now_unix() {
    timespec ts;
    clock_gettime(CLOCK_REALTIME, &ts);
    return ts.tv_sec + ts.tv_nsec / 1e9;
}

class Rsp2Source : public IqSource {
public:
    explicit Rsp2Source(Rsp2Options o) : opt_(std::move(o)) {}
    ~Rsp2Source() override { close(); }

    std::string name() const override { return std::string(sdr::model_word(model_)) + " " + serial_; }

    bool open(double rate_hz, double bw_khz, std::string& err) override {
        rate_ = rate_hz;
        counter_ = Rsp2Counter(static_cast<uint32_t>(rate_hz * MAX_FILL_S));
        if (sdrplay_api_Open() != sdrplay_api_Success) { err = "sdrplay_api_Open failed (is sdrplay.service running?)"; return false; }
        api_open_ = true;
        float ver = 0;
        sdrplay_api_ApiVersion(&ver);
        sdrplay_api_LockDeviceApi();
        sdrplay_api_DeviceT devs[8];
        unsigned int n = 0;
        sdrplay_api_GetDevices(devs, &n, 8);
        const int pick = pick_device(devs, n, opt_.serial);
        if (pick < 0) {
            // The words the launchers and their tests match (ale-scan-launch, test_image_qemu.sh), on any model.
            sdrplay_api_UnlockDeviceApi();
            err = "no RSP2 found" + (opt_.serial.empty() ? std::string() : " with serial " + opt_.serial);
            return false;
        }
        dev_ = devs[pick];
        model_ = sdr::model_of_hw(dev_.hwVer);
        // The model's own defaults for what the caller left open; an RSP2 gets the values it always had.
        ant_ = opt_.antenna ? opt_.antenna : sdr::default_antenna(model_);
        if (!sdr::antenna_ok(model_, ant_)) {
            sdrplay_api_UnlockDeviceApi();
            err = std::string("antenna ") + ant_ + " is not an input of the " + sdr::model_name(model_) + " (" +
                  sdr::antennas(model_) + ")";
            return false;
        }
        const sdr::LnaDefaults d = sdr::lna_defaults(model_);
        lna_mid_ = opt_.lna_state >= 0 ? opt_.lna_state : d.mid;
        lna_high_ = opt_.lna_high >= 0 ? opt_.lna_high : d.high;
        lna_low_ = opt_.lna_low >= 0 ? opt_.lna_low : d.low;
        if (sdrplay_api_SelectDevice(&dev_) != sdrplay_api_Success) {
            sdrplay_api_UnlockDeviceApi();
            err = "sdrplay_api_SelectDevice failed (radio in use by another program?)";
            return false;
        }
        selected_ = true;
        sdrplay_api_UnlockDeviceApi();
        serial_ = dev_.SerNo;

        sdrplay_api_DeviceParamsT* p = nullptr;
        if (sdrplay_api_GetDeviceParams(dev_.dev, &p) != sdrplay_api_Success || !p || !p->rxChannelA) {
            err = "sdrplay_api_GetDeviceParams failed";
            return false;
        }
        params_ = p;
        p->devParams->fsFreq.fsHz = rate_hz;
        auto* ch = p->rxChannelA;
        ch->tunerParams.bwType = static_cast<sdrplay_api_Bw_MHzT>(static_cast<int>(bw_khz));
        ch->tunerParams.ifType = sdrplay_api_IF_Zero;
        ch->tunerParams.gain.gRdB = opt_.if_gr_db;
        // The opening state at the opening 10 MHz, inside the model's range there (tune() sets each window's).
        lna_now_ = std::min(lna_mid_, sdr::lna_max(model_, ant_, 10e6));
        ch->tunerParams.gain.LNAstate = static_cast<unsigned char>(lna_now_);
        ch->tunerParams.rfFreq.rfHz = 10e6;
        ch->ctrlParams.agc.enable = sdrplay_api_AGC_DISABLE;
        ch->ctrlParams.decimation.enable = 0;
        if (model_ == sdr::Model::Rsp2) {
            ch->rsp2TunerParams.antennaSel = ant_ == 'B' ? sdrplay_api_Rsp2_ANTENNA_B : sdrplay_api_Rsp2_ANTENNA_A;
            ch->rsp2TunerParams.amPortSel = ant_ == 'H' ? sdrplay_api_Rsp2_AMPORT_1 : sdrplay_api_Rsp2_AMPORT_2;
        } else {
            // The RSPdx's input is a device parameter (API guide 3.15: devParams->rspDxParams.antennaSel);
            // HDR and the notches stay at the API's defaults (off). The bias-T is set off here and never
            // turned on: on the RSPdx-R2 it puts 4.7 V on input B (its datasheet), and nothing here powers
            // anything through an antenna lead. B is then only ever a plain 50-ohm input.
            p->devParams->rspDxParams.biasTEnable = 0;
            p->devParams->rspDxParams.antennaSel = ant_ == 'C'   ? sdrplay_api_RspDx_ANTENNA_C
                                                   : ant_ == 'B' ? sdrplay_api_RspDx_ANTENNA_B
                                                                 : sdrplay_api_RspDx_ANTENNA_A;
        }

        sdrplay_api_CallbackFnsT cb{};
        cb.StreamACbFn = &Rsp2Source::stream_cb;
        cb.StreamBCbFn = nullptr;
        cb.EventCbFn = &Rsp2Source::event_cb;
        if (sdrplay_api_Init(dev_.dev, &cb, this) != sdrplay_api_Success) {
            err = "sdrplay_api_Init failed";
            return false;
        }
        inited_ = true;
        center_ = 10e6;
        return true;
    }

    unsigned overloads() const override { return overloads_.load(); }

    bool tune(double center_hz, std::string& err, int lna_extra) override {
        {
            std::lock_guard<std::mutex> lk(mtx_);
            q_.clear();
            waiting_rf_ = true;  // drop until the API says the new frequency is in
            settle_left_ = static_cast<uint64_t>(rate_ * 0.010);
            counter_.retune();  // the retune gap is deliberate: never filled
        }
        params_->rxChannelA->tunerParams.rfFreq.rfHz = center_hz;
        auto r = sdrplay_api_Update(dev_.dev, sdrplay_api_Tuner_A, sdrplay_api_Update_Tuner_Frf,
                                    sdrplay_api_Update_Ext1_None);
        if (r != sdrplay_api_Success) {
            err = std::string("retune failed: ") + sdrplay_api_GetErrorString(r);
            return false;
        }
        center_ = center_hz;
        // Per-band LNA, as phoenix-wwv's table on the Hi-Z dipole: one step less at
        // and above HIGH_BAND_HZ.
        int lna = center_hz >= opt_.high_band_hz ? lna_high_ : center_hz < opt_.low_band_hz ? lna_low_ : lna_mid_;
        // The model's LNA states on this input at this frequency (sdr::lna_max). RSP2: 0..4 on the
        // Hi-Z port, 0..8 on A/B at HF. State 5 on Hi-Z is refused with OutOfRange (seen on air: the
        // scanner exited and restarted).
        const int lna_max = sdr::lna_max(model_, ant_, center_hz);
        lna = std::max(0, std::min(lna_max, lna + lna_extra));
        if (lna != lna_now_) {
            params_->rxChannelA->tunerParams.gain.LNAstate = static_cast<unsigned char>(lna);
            r = sdrplay_api_Update(dev_.dev, sdrplay_api_Tuner_A, sdrplay_api_Update_Tuner_Gr,
                                   sdrplay_api_Update_Ext1_None);
            if (r != sdrplay_api_Success) {
                // Keep the old gain and carry on: a refused gain step must not stop the scan.
                params_->rxChannelA->tunerParams.gain.LNAstate = static_cast<unsigned char>(lna_now_);
                std::fprintf(stderr, "ale-scan: rsp2 LNA %d refused (%s); staying at %d\n", lna,
                             sdrplay_api_GetErrorString(r), lna_now_);
                return true;
            }
            lna_now_ = lna;
        }
        return true;
    }

    bool read(IqBlock& b, size_t n) override {
        std::unique_lock<std::mutex> lk(mtx_);
        if (!cv_.wait_for(lk, std::chrono::seconds(5), [&] { return q_.samples() >= n || dead_; })) {
            dead_ = true;  // stalled: no samples for 5 s
        }
        if (dead_ && q_.samples() < n) return false;
        b.gap_before = pending_gap_;
        b.count_reset = pending_count_reset_;
        pending_gap_ = false;
        pending_count_reset_ = false;
        // Time from the sample count on the smoothed timeline (see update_t0).
        q_.read(b, n, t0_, rate_);
        return true;
    }

    bool time_of(uint64_t num, double& t) override {
        std::lock_guard<std::mutex> lk(mtx_);
        if (win_.empty()) return false;
        t = t0_ + static_cast<double>(num) / rate_;
        return true;
    }

    void close() override {
        if (inited_) sdrplay_api_Uninit(dev_.dev);
        inited_ = false;
        if (selected_) sdrplay_api_ReleaseDevice(&dev_);
        selected_ = false;
        if (api_open_) sdrplay_api_Close();
        api_open_ = false;
    }

    // The first device of a model the source drives (and with that serial, when one is given), or -1.
    static int pick_device(const sdrplay_api_DeviceT* devs, unsigned n, const std::string& serial) {
        for (unsigned i = 0; i < n; ++i) {
            if (sdr::model_of_hw(devs[i].hwVer) == sdr::Model::None) continue;
            if (serial.empty() || serial == devs[i].SerNo) return static_cast<int>(i);
        }
        return -1;
    }

private:
    static void stream_cb(short* xi, short* xq, sdrplay_api_StreamCbParamsT* p, unsigned int n,
                          unsigned int reset, void* ctx) {
        auto* self = static_cast<Rsp2Source*>(ctx);
        const double arrival = now_unix();
        std::lock_guard<std::mutex> lk(self->mtx_);
        // Loss comes from the API's own sample counter (see Rsp2Counter).
        const uint32_t fsn = p->firstSampleNum;
        // GALE_RSP2_TRACE=FILE: every block whose counter is not the expected one, with
        // arrival time and queue depth (diagnosis only).
        FILE* trace = trace_file();
        if (trace && self->end_num_ && fsn != self->raw_next_)
            std::fprintf(trace, "%.6f fsn %u expect %u d %d n %u reset %u rf %u q %zu\n", arrival, fsn,
                         self->raw_next_, static_cast<int32_t>(fsn - self->raw_next_), n, reset, p->rfChanged,
                         self->q_.samples()),
            std::fflush(trace);
        self->raw_next_ = fsn + n;
        const CounterStep st = self->counter_.feed(fsn, n, reset != 0, !self->waiting_rf_, block_hash(xi, xq, n));
        // Each change of lap misread, with the totals: blocks numbered past a misread,
        // and of the repeated counters, how many carried new samples (fresh) or the same
        // samples again (stale: a re-delivered ring slot).
        if (trace && st.lap != self->lap_prev_)
            std::fprintf(trace, "%.6f lap %+d -> %+d lapped %llu fresh %llu stale %llu (totals)\n", arrival,
                         self->lap_prev_, st.lap, static_cast<unsigned long long>(self->counter_.lapped()),
                         static_cast<unsigned long long>(self->counter_.fresh()),
                         static_cast<unsigned long long>(self->counter_.stale())),
            std::fflush(trace);
        self->lap_prev_ = st.lap;
        const uint64_t num = st.num;
        self->end_num_ = std::max(self->end_num_, num + n);
        if (st.rebased) {
            self->win_.clear();  // the timeline re-forms from the blocks after it
            self->pending_gap_ = true;
            self->pending_count_reset_ = true;  // the loss cannot be sized
            self->note_gap(st.why, fsn, n, st.by);
        }
        self->update_t0(arrival, num + n);
        if (self->waiting_rf_) {
            if (!p->rfChanged) return;
            self->waiting_rf_ = false;
        }
        unsigned skip = 0;
        if (self->settle_left_) {
            skip = static_cast<unsigned>(std::min<uint64_t>(self->settle_left_, n));
            self->settle_left_ -= skip;
            if (skip == n) return;
        }
        if (st.overlap >= n - skip) return;  // all of it passed on already
        skip = std::max(skip, st.overlap);
        if (st.lost) self->q_.push_fill(st.lost, num - st.lost);  // at most MAX_FILL_S (counter_)
        if (st.stale)
            self->q_.push_fill(n - skip, num + skip);  // a re-delivered block: its samples are lost
        else
            self->q_.push(xi + skip, xq + skip, n - skip, num + skip);
        // Bound the stored data at ~2 s, and the queue, fill included, at MAX_FILL_S: a
        // reader that falls further behind than that skips the fill (see SampleQueue).
        const size_t skipped = self->q_.bound(static_cast<size_t>(self->rate_ * 2),
                                              static_cast<size_t>(self->rate_ * MAX_FILL_S));
        if (skipped) {
            self->pending_gap_ = true;
            self->note_gap("reader behind: fill skipped", fsn, n, static_cast<uint32_t>(skipped));
        }
        self->cv_.notify_one();
    }

    static void event_cb(sdrplay_api_EventT ev, sdrplay_api_TunerSelectT, sdrplay_api_EventParamsT* p, void* ctx) {
        auto* self = static_cast<Rsp2Source*>(ctx);
        if (ev == sdrplay_api_PowerOverloadChange) {
            bool on = p->powerOverloadParams.powerOverloadChangeType == sdrplay_api_Overload_Detected;
            if (on) ++self->overloads_;
            std::fprintf(stderr, "ale-scan: rsp2 ADC overload %s at %.3f MHz\n", on ? "DETECTED" : "corrected",
                         self->center_ / 1e6);
            sdrplay_api_Update(self->dev_.dev, sdrplay_api_Tuner_A, sdrplay_api_Update_Ctrl_OverloadMsgAck,
                               sdrplay_api_Update_Ext1_None);
        } else if (ev == sdrplay_api_DeviceRemoved) {
            std::fprintf(stderr, "ale-scan: rsp2 removed\n");
            std::lock_guard<std::mutex> lk(self->mtx_);
            self->dead_ = true;
            self->cv_.notify_one();
        }
    }

    Rsp2Options opt_;
    sdr::Model model_ = sdr::Model::None;
    char ant_ = 0;                             // the input in use
    int lna_mid_ = 0, lna_high_ = 0, lna_low_ = 0;  // the LNA states in use (opt_'s, else the model's)
    double rate_ = 0, center_ = 0;
    sdrplay_api_DeviceT dev_{};
    sdrplay_api_DeviceParamsT* params_ = nullptr;
    bool api_open_ = false, selected_ = false, inited_ = false;
    std::string serial_;

    std::mutex mtx_;
    std::condition_variable cv_;
    SampleQueue q_;
    Rsp2Counter counter_{static_cast<uint32_t>(8e6 * MAX_FILL_S)};  // set from the rate in open()
    uint64_t end_num_ = 0;  // stream number after the last block
    bool waiting_rf_ = false, pending_gap_ = false, pending_count_reset_ = false, dead_ = false;
    int lna_now_ = -1;
    std::atomic<unsigned> overloads_{0};
    uint64_t settle_left_ = 0;

    // Stream timeline. firstSampleNum (32 bits, wraps every 9 min at 8 MS/s) is
    // extended to 64. UTC of sample s = t0_ + s / rate, where t0_ is the least-delayed
    // block over the last 30 s: arrival minus the samples up to its end. A late USB
    // transfer only raises its own candidate, so it never shifts the timeline (a
    // single-block anchor gave one WWV fix 0.4 s off).
    // A counter restart (Rsp2Counter) drops the timeline so it re-forms from the
    // blocks after it.
    // Say why the timeline restarted: the first few of each burst, with the counter.
    void note_gap(const char* why, uint32_t fsn, unsigned n, uint32_t by = 0) {
        double now = now_unix();
        if (now - gap_note_t_ > 60) gap_notes_ = 0;
        if (gap_notes_++ < 5) {
            gap_note_t_ = now;
            std::fprintf(stderr, "ale-scan: rsp2 timeline restart: %s (firstSampleNum %u, n %u, by %u, lapped %llu)\n",
                         why, fsn, n, by, static_cast<unsigned long long>(counter_.lapped()));
        }
    }
    int gap_notes_ = 0;
    double gap_note_t_ = 0;
    uint32_t raw_next_ = 0;  // the API counter expected next (trace only)
    int lap_prev_ = 0;       // the last block's lap misread (trace only)

    // The trace file, kept under GALE_RSP2_TRACE_MB (default 32) MB: when it is full it
    // becomes FILE.1 (replacing the last one) and a new FILE starts. Callers hold mtx_.
    static FILE* trace_file() {
        static const char* path = std::getenv("GALE_RSP2_TRACE");
        static const long cap = [] {
            const char* m = std::getenv("GALE_RSP2_TRACE_MB");
            const long mb = m ? std::atol(m) : 32;
            return (mb > 0 ? mb : 32) * 1024L * 1024L;
        }();
        static FILE* f = path ? std::fopen(path, "a") : nullptr;
        if (f && std::ftell(f) > cap) {
            std::fclose(f);
            std::rename(path, (std::string(path) + ".1").c_str());
            f = std::fopen(path, "a");
        }
        return f;
    }
    void update_t0(double arrival, uint64_t end_num) {
        double cand = arrival - static_cast<double>(end_num) / rate_;
        while (!win_.empty() && win_.back().second >= cand) win_.pop_back();
        win_.emplace_back(arrival, cand);
        while (win_.front().first < arrival - 30.0) win_.pop_front();
        t0_ = win_.front().second;
        // Trace: every time the timeline has moved 1 ms from where it was last noted.
        if (FILE* tr = trace_file()) {
            if (t0_noted_ == 0 || std::fabs(t0_ - t0_noted_) >= 1e-3) {
                std::fprintf(tr, "%.6f t0 %.6f moved %+.3f ms (block delay now %.3f ms, window %zu)\n", arrival, t0_,
                             t0_noted_ == 0 ? 0.0 : (t0_ - t0_noted_) * 1e3, (cand - t0_) * 1e3, win_.size());
                std::fflush(tr);
                t0_noted_ = t0_;
            }
        }
    }
    double t0_noted_ = 0;
    std::deque<std::pair<double, double>> win_;  // (arrival, candidate t0), increasing candidates
    double t0_ = 0;
    // Larger losses break the stream; and the most queued, fill included.
    static constexpr double MAX_FILL_S = 10.0;
};

}  // namespace

std::unique_ptr<IqSource> make_rsp2_source(const Rsp2Options& o) { return std::make_unique<Rsp2Source>(o); }

sdr::Model sdrplay_probe(const std::string& serial, std::string& err) {
    if (sdrplay_api_Open() != sdrplay_api_Success) {
        err = "sdrplay_api_Open failed (is sdrplay.service running?)";
        return sdr::Model::None;
    }
    sdrplay_api_LockDeviceApi();
    sdrplay_api_DeviceT devs[8];
    unsigned int n = 0;
    sdrplay_api_GetDevices(devs, &n, 8);
    const int pick = Rsp2Source::pick_device(devs, n, serial);
    const sdr::Model m = pick < 0 ? sdr::Model::None : sdr::model_of_hw(devs[pick].hwVer);
    sdrplay_api_UnlockDeviceApi();
    sdrplay_api_Close();
    if (m == sdr::Model::None)
        err = "no RSP2 found" + (serial.empty() ? std::string() : " with serial " + serial);
    return m;
}

}  // namespace gale
