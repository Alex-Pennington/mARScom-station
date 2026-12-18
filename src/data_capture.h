// SPDX-License-Identifier: GPL-3.0-or-later
//
// Capture of data transmissions (MIL-STD-188-110A serial tone and the like) on an
// ALE channel, as 8 kHz WAV, for the m110a modem work.
//
// A 110A signal is 8-PSK at 2400 baud on an 1800 Hz carrier: a flat, wide block
// from about 600 to 3000 Hz. The channel audio has slow AGC, so absolute level
// says little; spectral shape does. Every 32 ms a 256-point spectrum is taken and
// averaged over 0.25 s; the signal is "data-like" when
//   - the 900..2700 Hz band is at least DATA_RATIO_DB above the 200..450 Hz band
//     (white noise and voice are not; 110A's lower band edge is near 600 Hz), and
//   - the 900..2700 Hz band is flat (spectral flatness >= DATA_FLATNESS), which
//     ALE's eight tones, CW and single carriers are not.
// Data-like for DATA_ON_S starts a capture (with PREROLL_S of audio before it);
// not data-like for DATA_OFF_S ends it. While the ALE decoder sees traffic on the
// channel, nothing counts as data-like (ALE's hopping tones look flat when averaged). A capture is also started for LINK_HOLD_S
// after an ALE call on the channel, since a link is usually followed by data.
//
// Time is the visit's audio sample index, absolute: sample k of the visit is UTC
// unix0 + k / RATE. A capture's start is the index of its first sample, so the name and
// "utc_start_unix" are exact to the sample. Samples the front end lost (lose(), or a jump
// in the index) are written as zeros, so index stays time, and recorded in the sidecar as
// "lost": [[offset_s, seconds], ...] from the capture's start, with "lost_s" in all.
// Audio for indices already written (a visit resumed after a link loss starts a little
// before where the engine had got to) is dropped: the capture is continuous.

#pragma once

#include <algorithm>
#include <cmath>
#include <complex>
#include <cstdint>
#include <cstring>
#include <cerrno>
#include <cstdio>
#include <deque>
#include <functional>
#include <string>
#include <vector>

namespace gale {

class DataCapture {
public:
    static constexpr int RATE = 8000;
    static constexpr int NFFT = 256;
    static constexpr int AVG = 8;  // 8 x 32 ms = 0.256 s
    static constexpr double DATA_RATIO_DB = 8.0;
    static constexpr double DATA_FLATNESS = 0.45;
    static constexpr double DATA_ON_S = 1.0, DATA_OFF_S = 3.0;
    static constexpr double PREROLL_S = 2.0, LINK_HOLD_S = 30.0, MAX_S = 600.0, MIN_S = 2.0;
    static constexpr size_t VOICE_FRAMES = 31;        // 31 x 32 ms ~ 1 s
    static constexpr double VOICE_SPREAD_DB = 9.0;     // noise on air: ~2 dB
    static constexpr double VOICED_PERIODICITY = 0.45; // band-limited autocorrelation at a pitch lag (noise: p90 ~0.27)
    static constexpr double VOICED_MAX_TONE_SHARE = 0.6;  // one line carrying more is a carrier, not a voice
    static constexpr size_t VOICED_MIN_FRAMES = 6;     // of the last 31 (~1 s)
    static constexpr double VOICE_ON_S = 0.5, VOICE_OFF_S = 5.0, VOICE_WARMUP_S = 1.5;


    DataCapture() : win_(NFFT) {
        for (int i = 0; i < NFFT; ++i) win_[i] = static_cast<float>(0.5 - 0.5 * std::cos(2 * M_PI * i / NFFT));
        psd_.assign(NFFT / 2, 0.0);
    }

    ~DataCapture() { stop(0); }

    // Feed audio. idx: the visit's audio sample index of a[0]. unix0: UTC of index 0.
    // Returns true while capturing. ale_busy: the channel's ALE decoder saw traffic in
    // the last moment; ALE's hopping tones average to a flat spectrum too, so they never
    // start a capture. A jump forward in idx is a loss (filled, recorded); indices
    // already taken are dropped.
    bool push(const int16_t* a, size_t n, uint64_t idx, double unix0, const std::string& base_dir,
              const std::string& tag, const std::string& sidecar_extra, bool ale_busy) {
        ale_busy_ = ale_busy;
        last_unix0_ = unix0;
        last_tag_ = tag;
        if (have_pos_ && idx < cur_) {
            const uint64_t drop = std::min<uint64_t>(cur_ - idx, n);
            a += drop;
            n -= static_cast<size_t>(drop);
            idx += drop;
        }
        if (n == 0) return wav_ != nullptr;
        if (have_pos_ && idx > cur_) {
            const uint64_t from = cur_;
            lose(from, idx - from, false, unix0, base_dir, tag, sidecar_extra);
        }
        have_pos_ = true;
        cur_ = idx;
        for (size_t i = 0; i < n; ++i) {
            pre_.push_back(a[i]);
            if (pre_.size() > static_cast<size_t>(PREROLL_S * RATE)) pre_.pop_front();
            if (wav_) put16(a[i]), ++written_;
            ++cur_;
            frame_.push_back(a[i]);
            if (frame_.size() == NFFT) {
                analyse();
                frame_.clear();
                step(static_cast<double>(cur_) / RATE, unix0, base_dir, tag, sidecar_extra);
            }
        }
        check_io();
        return wav_ != nullptr;
    }

    // Where a capture goes when its directory stops taking writes (the store failed): the
    // capture in hand goes on there in a new file from where it is (its pre-roll repeats
    // the last 2 s; its sidecar says "continued"), and a capture that cannot be created in
    // its directory is created there. on_io_error(dir) is told once per failure.
    void set_fallback(const std::string& dir, std::function<void(const std::string&)> on_io_error) {
        fallback_ = dir;
        on_io_error_ = std::move(on_io_error);
    }

    // n audio samples from index idx were lost by the front end. in_audio: they arrive
    // (as zero fill) in the audio that follows; otherwise they never will, and zeros take
    // their place here.
    void lose(uint64_t idx, uint64_t n, bool in_audio, double unix0, const std::string& base_dir,
              const std::string& tag, const std::string& sidecar_extra) {
        if (n == 0) return;
        if (in_audio) {
            note_loss(idx, n);
            return;
        }
        if (have_pos_ && idx > cur_) {  // a jump before it is lost as well
            n += idx - cur_;
            idx = cur_;
        }
        if (have_pos_ && idx < cur_) {  // part of it is written already
            if (idx + n <= cur_) return;
            n -= cur_ - idx;
            idx = cur_;
        }
        note_loss(idx, n);
        static const std::vector<int16_t> zeros(RATE);
        const bool b = ale_busy_;
        while (n) {
            const size_t k = static_cast<size_t>(std::min<uint64_t>(n, zeros.size()));
            if (!have_pos_) { have_pos_ = true; cur_ = idx; }
            push(zeros.data(), k, idx, unix0, base_dir, tag, sidecar_extra, b);
            idx += k;
            n -= k;
        }
    }

    // The visit went back to the engine after a link loss and this capture goes on.
    void resumed() { ++resumes_; }
    // The visit's audio index after the last sample taken (0 before any).
    uint64_t position() const { return cur_; }

    // An ALE call was heard on this channel at stream time t (s, the visit's audio index
    // / RATE): capture what follows.
    void link_seen(double t) { link_until_ = t + LINK_HOLD_S; }

    // An ALE word was decoded on this channel at this carrier offset (Hz, + = above the
    // dial). The last one goes in the sidecar as "ale_offset_hz", for the modems.
    void ale_word(double offset_hz) { ale_offset_hz_ = offset_hz; have_offset_ = true; }

    // Called with the WAV's path when a capture is kept, after its sidecar is written.
    void on_close(std::function<void(const std::string&)> f) { on_close_ = std::move(f); }

    // Also capture voice (speech-like level swings) on this channel: for voice nets.
    void enable_voice() { voice_enabled_ = true; }
    bool voice_active() const { return voice_; }

    // Record everything on this channel for the rest of the visit (a scheduled net).
    void force(const std::string& label) { forced_ = true; label_ = label; }

    bool active() const { return wav_ != nullptr; }
    double last_data_like() const { return last_like_; }

    void stop(double /*t*/) {
        if (!wav_) return;
        finish_wav();
    }

private:
    void check_io() {
        if (!wav_ || (!std::ferror(wav_) && std::fflush(wav_) == 0)) return;
        const std::string dir = base_.substr(0, base_.rfind('/'));
        std::fclose(wav_);  // on the failed device: errors ignored
        wav_ = nullptr;
        if (on_io_error_) on_io_error_(dir);
        if (fallback_.empty() || dir == fallback_) return;
        start(static_cast<double>(cur_) / RATE, last_unix0_, fallback_, last_tag_, extra_ + ",\"continued\":true", why_);
    }

    void note_loss(uint64_t idx, uint64_t n) {
        losses_.push_back({idx, n});
        while (losses_.size() > MAX_LOSSES) losses_.pop_front();
    }

    void analyse() {
        // Voice: speech rises and falls by syllable, so the frame energy over the last
        // second spreads widely; steady noise and data do not (on air: ~2 dB).
        double e = 0;
        for (int i = 0; i < NFFT; ++i) e += static_cast<double>(frame_[i]) * frame_[i];
        edb_.push_back(10 * std::log10(e / NFFT + 1));
        if (edb_.size() > VOICE_FRAMES) edb_.pop_front();
        if (edb_.size() == VOICE_FRAMES) {
            std::vector<double> v(edb_.begin(), edb_.end());
            std::sort(v.begin(), v.end());
            double spread = v[v.size() * 9 / 10] - v[v.size() / 10];
            // Speech: level swings by syllable AND pitch in the voice band, spread over
            // harmonics. Static crashes swing without pitch; carriers and heterodynes
            // are periodic but one line (on air these were every false capture).
            size_t nv = 0;
            for (bool b : voiced_) nv += b;
            voice_ = spread >= VOICE_SPREAD_DB && nv >= VOICED_MIN_FRAMES && !ale_busy_;
            last_spread_db_ = spread;
        }
        std::vector<std::complex<float>> x(NFFT);
        for (int i = 0; i < NFFT; ++i) x[i] = std::complex<float>(frame_[i] * win_[i], 0);
        fft(x);
        for (int k = 0; k < NFFT / 2; ++k) psd_[k] += std::norm(x[k]);
        {
            const int k0 = 300 * NFFT / RATE, k1 = 2500 * NFFT / RATE;
            std::vector<std::complex<float>> pw(NFFT, 0);
            double tot = 0, top = 0;
            for (int k = k0; k <= k1; ++k) {
                float v = std::norm(x[k]);
                pw[k] = pw[NFFT - k] = v;
                tot += v;
            }
            for (int k = k0 + 1; k < k1; ++k) top = std::max(top, double(std::norm(x[k - 1]) + std::norm(x[k]) + std::norm(x[k + 1])));
            for (auto& c : pw) c = std::conj(c);
            fft(pw);  // inverse up to scale: autocorrelation of the band-limited frame
            double r0 = pw[0].real(), rmax = 0;
            for (int lag = RATE / 300; lag <= RATE / 80; ++lag) rmax = std::max(rmax, double(pw[lag].real()));
            bool voiced = r0 > 0 && rmax / r0 > VOICED_PERIODICITY && tot > 0 && top / tot < VOICED_MAX_TONE_SHARE;
            voiced_.push_back(voiced);
            if (voiced_.size() > VOICE_FRAMES) voiced_.pop_front();
        }
        if (++navg_ < AVG) return;
        // Band powers and flatness on the averaged spectrum.
        auto bin = [](double hz) { return static_cast<int>(hz * NFFT / RATE); };
        double lo = 0, hi = 0, logsum = 0;
        int nlo = 0, nhi = 0;
        for (int k = bin(200); k <= bin(450); ++k) lo += psd_[k], ++nlo;
        for (int k = bin(900); k <= bin(2700); ++k) {
            hi += psd_[k];
            logsum += std::log(psd_[k] + 1e-12);
            ++nhi;
        }
        double ratio_db = 10 * std::log10((hi / nhi + 1e-12) / (lo / nlo + 1e-12));
        double flat = std::exp(logsum / nhi) / (hi / nhi + 1e-12);
        like_ = ratio_db >= DATA_RATIO_DB && flat >= DATA_FLATNESS && !ale_busy_;
        last_ratio_db_ = ratio_db;
        last_flat_ = flat;
        std::fill(psd_.begin(), psd_.end(), 0.0);
        navg_ = 0;
    }

    void step(double t, double unix0, const std::string& dir, const std::string& tag, const std::string& extra) {
        if (like_) {
            if (like_since_ < 0) like_since_ = t;
            last_like_ = t;
        } else {
            like_since_ = -1;
        }
        if (t < VOICE_WARMUP_S) voice_ = false;  // channel AGC still settling at a visit's start
        if (voice_) {
            if (voice_since_ < 0) voice_since_ = t;
            last_voice_ = t;
        } else {
            voice_since_ = -1;
        }
        bool voice_on = voice_ && voice_enabled_ && voice_since_ >= 0 && t - voice_since_ >= VOICE_ON_S;
        bool data_on = like_since_ >= 0 && t - like_since_ >= DATA_ON_S;
        bool link_on = t < link_until_;
        if (!wav_ && forced_) {
            // The order's label is record_label; it is the label too only when the service plan
            // gave the channel none (docs/station-controller.md, "Captures carry their channel").
            std::string rec = ",\"record_label\":\"" + label_ + "\"";
            if (extra.find(",\"label\":") == std::string::npos) rec += ",\"label\":\"" + label_ + "\"";
            start(t, unix0, dir, tag, extra + rec, "net");
            return;
        }
        if (forced_) return;  // a net recording runs to the end of the visit
        if (!wav_ && (data_on || link_on || voice_on))
            start(t, unix0, dir, tag, extra, data_on ? "data" : voice_on ? "voice" : "after-link");
        if (wav_) {
            bool quiet = t - last_like_ >= DATA_OFF_S && t >= link_until_ &&
                         (!voice_enabled_ || t - last_voice_ >= VOICE_OFF_S);
            if (quiet || t - started_ >= MAX_S) finish_wav();
        }
    }

    void start(double t, double unix0, const std::string& dir, const std::string& tag, const std::string& extra,
               const char* why) {
        // The first sample written is the oldest of the pre-roll: index cur_ - pre_.size().
        first_ = cur_ - pre_.size();
        double u = unix0 + static_cast<double>(first_) / RATE;
        time_t s = static_cast<time_t>(u);
        struct tm tm;
        gmtime_r(&s, &tm);
        char name[256];
        std::snprintf(name, sizeof name, "%s/%04d%02d%02dT%02d%02d%02dZ_%s", dir.c_str(), tm.tm_year + 1900,
                      tm.tm_mon + 1, tm.tm_mday, tm.tm_hour, tm.tm_min, tm.tm_sec, tag.c_str());
        wav_ = open_new(name);
        if (!wav_ && errno != EEXIST && !fallback_.empty() && dir != fallback_) {
            if (on_io_error_) on_io_error_(dir);
            std::snprintf(name, sizeof name, "%s/%04d%02d%02dT%02d%02d%02dZ_%s", fallback_.c_str(), tm.tm_year + 1900,
                          tm.tm_mon + 1, tm.tm_mday, tm.tm_hour, tm.tm_min, tm.tm_sec, tag.c_str());
            wav_ = open_new(name);
        }
        if (!wav_) return;
        unsigned char hdr[44] = {};
        std::fwrite(hdr, 1, 44, wav_);  // header written on finish
        written_ = 0;
        for (int16_t v : pre_) put16(v), ++written_;
        started_ = t;
        unix_start_ = u;
        why_ = why;
        extra_ = extra;
        peak_ratio_db_ = last_ratio_db_;
        resumes_ = 0;
    }

    // A capture never opens a file that is there (a verdict job's WAV of the same stem, a
    // capture of the same second): BASE.wav is created exclusively, and on a clash
    // BASE.dup2.wav, BASE.dup3.wav, ... Sets base_.
    FILE* open_new(const std::string& base) {
        for (int k = 1; k < 100; ++k) {
            base_ = k == 1 ? base : base + ".dup" + std::to_string(k);
            if (FILE* j = std::fopen((base_ + ".json").c_str(), "re")) {  // that stem's sidecar is taken
                std::fclose(j);
                errno = EEXIST;
                continue;
            }
            FILE* f = std::fopen((base_ + ".wav").c_str(), "wbxe");  // x: O_EXCL; e: close-on-exec (glibc)
            if (f || errno != EEXIST) return f;
        }
        return nullptr;
    }

    void finish_wav() {
        uint32_t data = static_cast<uint32_t>(written_ * 2);
        unsigned char h[44];
        auto le32 = [](unsigned char* p, uint32_t v) { p[0] = v; p[1] = v >> 8; p[2] = v >> 16; p[3] = v >> 24; };
        std::memcpy(h, "RIFF", 4); le32(h + 4, 36 + data); std::memcpy(h + 8, "WAVEfmt ", 8);
        le32(h + 16, 16); h[20] = 1; h[21] = 0; h[22] = 1; h[23] = 0; le32(h + 24, RATE); le32(h + 28, RATE * 2);
        h[32] = 2; h[33] = 0; h[34] = 16; h[35] = 0; std::memcpy(h + 36, "data", 4); le32(h + 40, data);
        std::fseek(wav_, 0, SEEK_SET);
        std::fwrite(h, 1, 44, wav_);
        std::fclose(wav_);
        wav_ = nullptr;
        double secs = static_cast<double>(written_) / RATE;
        if (secs < MIN_S + PREROLL_S && (why_ == std::string("data") || why_ == std::string("voice"))) {
            std::remove((base_ + ".wav").c_str());  // a blip, not a transmission
            return;
        }
        if (FILE* j = std::fopen((base_ + ".json").c_str(), "w")) {
            char off[48] = "";
            if (have_offset_) std::snprintf(off, sizeof off, ",\"ale_offset_hz\":%.0f", ale_offset_hz_);
            // Losses inside this capture: [offset from its first sample, length], seconds.
            std::string lost = "[";
            uint64_t lost_n = 0;
            const uint64_t end = first_ + written_;
            // Inside this capture, in order, overlaps merged (a span can be told twice:
            // once live and again with the audio sent after a link loss).
            std::vector<std::pair<uint64_t, uint64_t>> in;  // [a, b)
            for (auto& l : losses_) {
                const uint64_t a = std::max(l.first, first_), b = std::min(l.first + l.second, end);
                if (b > a) in.emplace_back(a, b);
            }
            std::sort(in.begin(), in.end());
            std::vector<std::pair<uint64_t, uint64_t>> merged;
            for (auto& x : in) {
                if (!merged.empty() && x.first <= merged.back().second) merged.back().second = std::max(merged.back().second, x.second);
                else merged.push_back(x);
            }
            for (auto& [a, b] : merged) {
                lost_n += b - a;
                char e[64];
                std::snprintf(e, sizeof e, "%s[%.6f,%.6f]", lost.size() > 1 ? "," : "",
                              static_cast<double>(a - first_) / RATE, static_cast<double>(b - a) / RATE);
                lost += e;
            }
            lost += "]";
            std::fprintf(j, "{\"utc_start_unix\":%.6f,\"seconds\":%.6f,\"trigger\":\"%s\",\"band_ratio_db\":%.1f,"
                            "\"flatness\":%.2f,\"energy_spread_db\":%.1f,\"rate\":%d,\"lost_s\":%.6f,\"lost\":%s,"
                            "\"resumed\":%u%s%s}\n",
                         unix_start_, secs, why_, peak_ratio_db_, last_flat_, last_spread_db_, RATE,
                         static_cast<double>(lost_n) / RATE, lost.c_str(), resumes_, off, extra_.c_str());
            std::fclose(j);
            if (on_close_) on_close_(base_ + ".wav");
        }
    }

    void put16(int16_t v) {
        unsigned char b[2] = {static_cast<unsigned char>(v & 0xFF), static_cast<unsigned char>((v >> 8) & 0xFF)};
        std::fwrite(b, 1, 2, wav_);
    }

    static void fft(std::vector<std::complex<float>>& a) {
        const size_t n = a.size();
        for (size_t i = 1, j = 0; i < n; ++i) {
            size_t bit = n >> 1;
            for (; j & bit; bit >>= 1) j ^= bit;
            j ^= bit;
            if (i < j) std::swap(a[i], a[j]);
        }
        for (size_t len = 2; len <= n; len <<= 1) {
            double ang = -2 * M_PI / static_cast<double>(len);
            std::complex<float> wl(static_cast<float>(std::cos(ang)), static_cast<float>(std::sin(ang)));
            for (size_t i = 0; i < n; i += len) {
                std::complex<float> w(1, 0);
                for (size_t k = 0; k < len / 2; ++k) {
                    std::complex<float> u = a[i + k], v = a[i + k + len / 2] * w;
                    a[i + k] = u + v;
                    a[i + k + len / 2] = u - v;
                    w *= wl;
                }
            }
        }
    }

    std::vector<float> win_;
    std::vector<double> psd_;
    std::vector<int16_t> frame_;
    std::deque<int16_t> pre_;
    int navg_ = 0;
    bool like_ = false, ale_busy_ = false, forced_ = false, voice_ = false, voice_enabled_ = false;
    std::deque<double> edb_;
    std::deque<bool> voiced_;
    double voice_since_ = -1, last_voice_ = -1e9, last_spread_db_ = 0;
    std::string label_;
    double like_since_ = -1, last_like_ = -1e9, link_until_ = -1e9;
    double last_ratio_db_ = 0, last_flat_ = 0, peak_ratio_db_ = 0;
    double ale_offset_hz_ = 0;
    bool have_offset_ = false;
    std::function<void(const std::string&)> on_close_, on_io_error_;
    std::string fallback_, last_tag_;
    double last_unix0_ = 0;
    FILE* wav_ = nullptr;
    std::string base_, extra_;
    const char* why_ = "";
    uint64_t written_ = 0;
    double started_ = 0, unix_start_ = 0;
    // The visit's audio index: of the next sample (cur_), and of the capture's first.
    bool have_pos_ = false;
    uint64_t cur_ = 0, first_ = 0;
    static constexpr size_t MAX_LOSSES = 4096;
    std::deque<std::pair<uint64_t, uint64_t>> losses_;  // (index, samples), recent first-to-last
    unsigned resumes_ = 0;
};

}  // namespace gale
