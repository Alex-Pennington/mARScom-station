// SPDX-License-Identifier: GPL-3.0-or-later
//
// RTL-SDR source for ale-scan and rtl-record: librtlsdr behind the RtlDriver calls of
// src/rtlsdr_source.h, where the stream's bookkeeping is (and is tested off-air).
//
// Only calls librtlsdr 0.6.0 has (Raspberry Pi OS bookworm's package; trixie's is newer): fixed
// tuner gain, RTL AGC off, direct sampling by option or by the tuner, async USB reads.

#include "rtlsdr_source.h"

#include <rtl-sdr.h>

namespace gale {
namespace {

static_assert(int(RTLSDR_TUNER_R820T) == int(rtl::TUNER_R820T) && int(RTLSDR_TUNER_R828D) == int(rtl::TUNER_R828D),
              "rtl::Tuner follows librtlsdr's enum rtlsdr_tuner");

class LibRtlDriver : public rtl::RtlDriver {
public:
    ~LibRtlDriver() override { close(); }

    bool open(uint32_t index, std::string& desc, std::string& err) override {
        const uint32_t n = rtlsdr_get_device_count();
        if (index >= n) {
            err = n ? "no RTL-SDR at index " + std::to_string(index) + " (" + std::to_string(n) + " found)"
                    : "no RTL-SDR found";
            return false;
        }
        if (rtlsdr_open(&dev_, index) != 0 || !dev_) {
            dev_ = nullptr;
            err = "rtlsdr_open failed (in use by another program, or the DVB kernel driver holds it?)";
            return false;
        }
        const char* nm = rtlsdr_get_device_name(index);
        desc = "#" + std::to_string(index) + " (" + (nm ? nm : "?") + ", tuner " + tuner_name() + ")";
        return true;
    }
    int tuner_type() override { return dev_ ? static_cast<int>(rtlsdr_get_tuner_type(dev_)) : 0; }
    bool set_rate(uint32_t rate, uint32_t& actual) override {
        if (rtlsdr_set_sample_rate(dev_, rate) != 0) return false;
        actual = rtlsdr_get_sample_rate(dev_);
        return true;
    }
    bool set_direct(int mode) override { return rtlsdr_set_direct_sampling(dev_, mode) == 0; }
    bool set_ppm(int ppm) override {
        const int r = rtlsdr_set_freq_correction(dev_, ppm);
        return r == 0 || r == -2;  // -2: already that value
    }
    std::vector<int> gains() override {
        const int n = rtlsdr_get_tuner_gains(dev_, nullptr);
        if (n <= 0) return {};
        std::vector<int> g(static_cast<size_t>(n));
        rtlsdr_get_tuner_gains(dev_, g.data());
        std::sort(g.begin(), g.end());
        return g;
    }
    bool set_gain(int tenths) override {
        if (rtlsdr_set_agc_mode(dev_, 0) != 0) return false;
        if (rtlsdr_set_tuner_gain_mode(dev_, 1) != 0) return false;
        return rtlsdr_set_tuner_gain(dev_, tenths) == 0;
    }
    bool set_freq(uint32_t hz) override { return rtlsdr_set_center_freq(dev_, hz) == 0; }
    bool reset_buffer() override { return rtlsdr_reset_buffer(dev_) == 0; }

    void run(const std::function<void(const uint8_t*, uint32_t)>& cb, uint32_t buf_num, uint32_t buf_len) override {
        cb_ = &cb;
        rtlsdr_read_async(dev_, &LibRtlDriver::async_cb, this, buf_num, buf_len);
        cb_ = nullptr;
    }
    void cancel() override {
        if (dev_) rtlsdr_cancel_async(dev_);
    }
    void close() override {
        if (dev_) rtlsdr_close(dev_);
        dev_ = nullptr;
    }

private:
    static void async_cb(unsigned char* buf, uint32_t len, void* ctx) {
        auto* self = static_cast<LibRtlDriver*>(ctx);
        if (self->cb_) (*self->cb_)(buf, len);
    }
    std::string tuner_name() const {
        switch (rtlsdr_get_tuner_type(dev_)) {
            case RTLSDR_TUNER_E4000: return "E4000";
            case RTLSDR_TUNER_FC0012: return "FC0012";
            case RTLSDR_TUNER_FC0013: return "FC0013";
            case RTLSDR_TUNER_FC2580: return "FC2580";
            case RTLSDR_TUNER_R820T: return "R820T";
            case RTLSDR_TUNER_R828D: return "R828D";
            default: return "unknown";
        }
    }
    rtlsdr_dev_t* dev_ = nullptr;
    const std::function<void(const uint8_t*, uint32_t)>* cb_ = nullptr;
};

}  // namespace

std::unique_ptr<IqSource> make_rtlsdr_source(const rtl::RtlsdrOptions& o) {
    return std::make_unique<rtl::RtlsdrSource>(std::make_unique<LibRtlDriver>(), o);
}

}  // namespace gale
