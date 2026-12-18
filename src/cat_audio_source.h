// SPDX-License-Identifier: GPL-3.0-or-later
//
// CatAudioSource: ale-scan's --source cat-audio (issue #172, route (b)). The input is a receiver's audio, not
// wideband I/Q: an IC-PCR2500 tuned by CAT, its USB audio read from an ALSA card.
//
//   audio   arecord, 48 kHz S16_LE mono raw, the arguments tools/gale_rx.py gives it (recorder_argv: -D, -f, -r,
//           -c, --buffer-time=2000000, -t raw), with -q and --period-time=10000 added (accepted by the
//           coordinator for route (b)): arecord's default period is a quarter of the buffer (500 ms), which would
//           hand the audio over in half-second lumps, as long as a 141B dwell, so a visit's audio would arrive a
//           whole Td late; -q keeps arecord's banner out of ale-scan's log. Each sample goes out as I, with Q = 0, at the window's centre: the dial. The
//           channelizer's sideband filter keeps audio 300-3300 Hz and rejects the mirror image a real signal has
//           at negative frequencies (tests/cat_audio_test.cpp proves it).
//   CAT     tools/radio_cat.py serve, a child with two pipes: "set HZ" on its stdin, one answer line on its
//           stdout ("ok ..." or "fail WHY"). ROUTE (b) TEST PATH: this makes ale-scan a second CAT writer,
//           against "only the station controller writes CAT" (docs/cat-hamlib.md, "Route (b) test path").
//
// tune() asks the helper and blocks until it answers, then the audio captured before the answer plus the data
// file's settle_s.after_set is discarded: read() returns only audio captured after that. A sample's capture time
// is its arrival less what arrived after it, anchored on the least-delayed chunk of the last 10 s (the sound
// card's clock drifts from the host's). The dwell counts only audio read, so CAT and settle never count as heard.
//
// The audio ending is the end of the source (issue #177): arecord exiting, its pipe reaching EOF or failing, or no
// audio for AUDIO_STALL_S. read() then returns false and failure() names the cause; ale-scan exits non-zero on it, so
// tester-scan's run.sh starts it again 30 s later. Before this, ale-scan went on tuning with no audio to hear.
//
// Test input (--audio-file HZ=FILE, tests only): raw S16_LE 48 kHz mono per dial, on one timeline at the radio's
// pace, in place of arecord; a dial with no file is silence. Tuning switches the file as the radio would switch
// its audio.

#pragma once

#include "iq_source.h"

#include <fcntl.h>
#include <spawn.h>
#include <poll.h>
#include <signal.h>
#include <sys/wait.h>
#include <unistd.h>

#include <algorithm>
#include <atomic>
#include <cerrno>
#include <chrono>
#include <cmath>
#include <condition_variable>
#include <cstring>
#include <deque>
#include <fstream>
#include <map>
#include <mutex>
#include <string>
#include <thread>
#include <utility>
#include <vector>

extern char** environ;

namespace gale {
namespace cat {

constexpr double RATE = 48000.0;
constexpr double TRW_S = 0.392;         // one ALE word (MIL-STD-188-141B Trw): the least a visit must hear
constexpr double ANCHOR_WINDOW_S = 10;  // capture times are anchored on the last 10 s of chunks
constexpr double READY_TIMEOUT_S = 20;  // the helper opens the port and identifies the radio
constexpr double ANSWER_TIMEOUT_S = 5;  // one set and its status
// No audio this long: the capture has stopped. arecord hands over a 10 ms period at a time and holds at most its
// 2 s buffer (--buffer-time=2000000): nothing for longer than the whole buffer is a capture that has stopped, and had
// it resumed its overrun would already have lost audio. 1 s more covers the device's open at the first tune. At Td
// 500 ms that is 6 visits deaf at most before ale-scan exits for a restart.
constexpr double AUDIO_STALL_S = 3;

struct Options {
    std::string device;                          // ALSA device for arecord -D
    std::string data_file, cat_port, helper;     // tools/radio_cat.py serve --data-file --port
    std::string python = "python3";
    std::map<long long, std::string> files;      // test: dial -> raw S16LE 48 kHz mono, in place of arecord
    // --cat-p95-ms, --settle-ms: measured values over the data file's (the receive-only walk passes its own
    // measure step's, so the walk does not wait for a commit of them). -1: the data file's.
    long cat_p95_ms = -1, settle_ms = -1;
};

// What the helper's ready line says.
struct Ready {
    bool set_only = false, measured = false;
    double cat_p95_s = -1, after_set_s = 0;
};

// "ready set-only cat_p95_ms=N after_set_ms=M", "ready set-only not-measured after_set_ms=M" or
// "ready read-back after_set_ms=M". False when the line is none of them.
inline bool parse_ready(const std::string& line, Ready& r) {
    r = Ready{};
    char kind[16] = {0}, what[40] = {0};
    long a = -1, b = -1;
    if (std::sscanf(line.c_str(), "ready %15s after_set_ms=%ld", kind, &a) == 2 && !std::strcmp(kind, "read-back")) {
        r.after_set_s = a / 1000.0;
        r.measured = true;  // a radio that reads back has its CAT time in each answer
        return a >= 0;
    }
    if (std::sscanf(line.c_str(), "ready %15s %39s after_set_ms=%ld", kind, what, &b) != 3 || std::strcmp(kind, "set-only")
        || b < 0)
        return false;
    r.set_only = true;
    r.after_set_s = b / 1000.0;
    if (!std::strcmp(what, "not-measured")) return true;
    if (std::sscanf(what, "cat_p95_ms=%ld", &a) != 1 || a < 0) return false;
    r.measured = true;
    r.cat_p95_s = a / 1000.0;
    return true;
}

// The 141B check at start: Td - (CAT p95 + settle) must hold one word. "" when it does, else the reason.
inline std::string dwell_refusal(const Ready& r, double td_s) {
    if (!r.measured) return "not measured: run the walk (the data file's settle_s.cat is null)";
    const double listen = td_s - (std::max(r.cat_p95_s, 0.0) + r.after_set_s);
    if (listen >= TRW_S) return "";
    char b[320];
    std::snprintf(b, sizeof b, "Td %.0f ms - (CAT p95 %.0f ms + settle %.0f ms) = %.0f ms of audio, under one word "
                  "(Trw %.0f ms): this scan rate cannot be kept on this radio", td_s * 1e3, r.cat_p95_s * 1e3,
                  r.after_set_s * 1e3, listen * 1e3, TRW_S * 1e3);
    return b;
}

// The visit clock (issue #180): visits on a fixed Td cadence. Visit k's slot is [T0 + k Td, T0 + (k + 1) Td) on the
// monotonic clock, and its listen runs to the audio captured at the slot's end, wherever inside the slot the tune
// answered. Before it a visit listened Td - CAT from the tune's answer, so it ended at its tune's request plus Td on
// capture time; but that audio is in hand only when arecord hands over its period (10 ms), so each visit started
// that much after the last one's slot and the cadence ran about 510 ms at Td 500 ms. On the fixed clock that
// hand-over, the CAT time, the settle and the loop's own setup all sit inside the slot: the listen is what is left.
// The clock starts again at the visit's start (a new T0) when the visit before was held past its listen by ALE
// activity (a hold extends a visit; the scan goes on from where it ended), and when the slot in hand would leave
// under one word (Trw) after lead_s (the CAT p95 and the settle): a late start is never made a short visit.
class VisitClock {
public:
    VisitClock(double td_s, double lead_s) : td_(td_s), lead_(lead_s) {}

    // At a visit's start: now (monotonic s) and whether the visit before was held. Returns the slot's end, the
    // capture time its listen runs to.
    double begin(double now, bool held) {
        const double next = end_;  // the slot after the last
        const bool keep = end_ > 0 && !held && now >= next - 0.005 && next + td_ - (now + lead_) >= TRW_S;
        start_ = keep ? next : now;
        end_ = start_ + td_;
        if (!keep) ++restarts_;
        return end_;
    }
    double slot_start() const { return start_; }
    unsigned long long restarts() const { return restarts_; }

private:
    double td_, lead_, start_ = 0, end_ = -1;
    unsigned long long restarts_ = 0;
};

class CatAudioSource : public IqSource {
public:
    explicit CatAudioSource(Options o) : o_(std::move(o)) {}
    ~CatAudioSource() override { close(); }

    bool open(double rate_hz, double, std::string& err) override {
        if (rate_hz != RATE) {
            err = "cat-audio: the plan's rate must be 48000 (an audio receiver's plan: tools/qrg_plan.py --audio-receiver)";
            return false;
        }
        ::signal(SIGPIPE, SIG_IGN);  // a helper that died is a failed write, not the end of ale-scan
        mono0_ = mono();
        unix0_ = std::chrono::duration<double>(std::chrono::system_clock::now().time_since_epoch()).count();
        std::vector<std::string> argv = {o_.python, "-I", o_.helper, "serve", "--data-file", o_.data_file, "--port", o_.cat_port};
        int to_child[2], from_child[2];
        if (::pipe(to_child) || ::pipe(from_child)) { err = "cat-audio: pipe failed"; return false; }
        if (!spawn(argv, to_child[0], from_child[1], -1, helper_pid_)) {
            err = "cat-audio: the CAT helper did not start";
            return false;
        }
        ::close(to_child[0]);
        ::close(from_child[1]);
        to_helper_ = to_child[1];
        from_helper_ = from_child[0];
        std::string line;
        if (!read_line(line, READY_TIMEOUT_S)) { err = "cat-audio: the CAT helper gave no ready line"; return false; }
        if (line.compare(0, 5, "fail ") == 0) { err = "cat-audio: the CAT helper refused: " + line.substr(5); return false; }
        if (!parse_ready(line, ready_)) { err = "cat-audio: the CAT helper's ready line is misshapen"; return false; }
        if (o_.cat_p95_ms >= 0) {
            ready_.cat_p95_s = o_.cat_p95_ms / 1000.0;
            ready_.measured = true;
        }
        if (o_.settle_ms >= 0) ready_.after_set_s = o_.settle_ms / 1000.0;
        for (auto& [hz, path] : o_.files) {
            std::ifstream f(path, std::ios::binary);
            if (!f) { err = "cat-audio: " + path + ": cannot open"; return false; }
            std::vector<char> raw((std::istreambuf_iterator<char>(f)), std::istreambuf_iterator<char>());
            auto& v = file_audio_[hz];
            v.resize(raw.size() / 2);
            std::memcpy(v.data(), raw.data(), v.size() * 2);
        }
        return true;
    }

    const Ready& ready() const { return ready_; }
    double last_cat_s() const { return last_cat_s_; }
    // The monotonic time (s) of the first audio the last tune keeps: its answer plus the settle.
    double ready_at() const { return ready_at_; }
    const std::string& last_answer() const { return last_answer_; }

    bool tune(double center_hz, std::string& err, int = 0) override {
        if (!audio_started_ && !start_audio(err)) return false;
        const long long hz = std::llround(center_hz);
        const double t_req = mono();
        const std::string req = "set " + std::to_string(hz) + "\n";
        if (::write(to_helper_, req.data(), req.size()) != static_cast<ssize_t>(req.size())) {
            err = "cat-audio: the CAT helper is gone";
            return false;
        }
        std::string line;
        if (!read_line(line, ANSWER_TIMEOUT_S)) { err = "cat-audio: the CAT helper did not answer a set"; return false; }
        const double t_ans = mono();
        last_cat_s_ = t_ans - t_req;
        last_answer_ = line;
        if (line.compare(0, 5, "fail ") == 0) { err = "cat-audio: the set failed: " + line.substr(5); return false; }
        if (line.compare(0, 3, "ok ") != 0) { err = "cat-audio: the CAT helper's answer is misshapen"; return false; }
        std::lock_guard<std::mutex> lk(m_);
        dial_ = hz;
        ready_at_ = t_ans + ready_.after_set_s;
        discarding_ = true;
        ++tunes_;
        return true;
    }

    bool read(IqBlock& b, size_t n) override {
        std::unique_lock<std::mutex> lk(m_);
        for (;;) {
            if (discarding_ && !buf_.empty()) {
                // Everything captured before the answer plus the settle goes. Captured times are on the anchor of
                // the moment, so this is decided again as audio arrives, until a sample past it is read.
                const double t0 = anchor();
                const double k_ready = std::ceil((ready_at_ - t0) * RATE);
                const uint64_t want = k_ready <= 0 ? 0 : static_cast<uint64_t>(k_ready);
                while (!buf_.empty() && first_ < want) {
                    buf_.pop_front();
                    ++first_;
                    ++discarded_;
                }
                if (!buf_.empty()) discarding_ = false;
            }
            if (!discarding_ && (buf_.size() >= n || (ended_ && !buf_.empty()))) break;
            if (ended_) {
                if (why_.empty()) why_ = "the audio ended";
                return false;
            }
            if (!cv_.wait_for(lk, std::chrono::duration<double>(AUDIO_STALL_S), [&] { return grew_; })) {
                char b[80];
                std::snprintf(b, sizeof b, "no audio for %.0f s: the capture has stopped", AUDIO_STALL_S);
                why_ = b;
                return false;
            }
            grew_ = false;
        }
        const size_t got = std::min(n, buf_.size());
        b.iq.assign(got * 2, 0);
        for (size_t i = 0; i < got; ++i) b.iq[2 * i] = buf_[i];
        buf_.erase(buf_.begin(), buf_.begin() + static_cast<long>(got));
        b.num = first_;
        b.unix_first = unix0_ + (anchor() + static_cast<double>(first_) / RATE - mono0_);
        b.gap_before = false;
        b.count_reset = false;
        b.filled = 0;
        first_ += got;
        return true;
    }

    void close() override {
        if (to_helper_ >= 0) {
            const char q[] = "quit\n";
            (void)!::write(to_helper_, q, sizeof q - 1);
            ::close(to_helper_);
            to_helper_ = -1;
        }
        reap(helper_pid_, 3.0);
        if (from_helper_ >= 0) { ::close(from_helper_); from_helper_ = -1; }
        stop_ = true;
        if (arecord_pid_ > 0) ::kill(arecord_pid_, SIGTERM);
        if (producer_.joinable()) producer_.join();
        reap(arecord_pid_, 3.0);
        if (audio_fd_ >= 0) { ::close(audio_fd_); audio_fd_ = -1; }
    }

    // Why the audio ended ("" while it runs): read() returned false for it.
    std::string failure() {
        std::lock_guard<std::mutex> lk(m_);
        return why_;
    }

    std::string name() const override { return o_.files.empty() ? "cat-audio" : "cat-audio (test files)"; }
    unsigned long long tunes() const { return tunes_; }
    unsigned long long discarded() const { return discarded_; }

private:
    static double mono() {
        return std::chrono::duration<double>(std::chrono::steady_clock::now().time_since_epoch()).count();
    }

    // The monotonic time of stream sample 0: the least-delayed chunk of the last ANCHOR_WINDOW_S. Under m_.
    double anchor() const {
        double t = 1e300;
        for (auto& [arr, cand] : anchors_) t = std::min(t, cand);
        return anchors_.empty() ? mono() : t;
    }

    static bool spawn(const std::vector<std::string>& args, int in_fd, int out_fd, int close_fd, pid_t& pid) {
        posix_spawn_file_actions_t fa;
        posix_spawn_file_actions_init(&fa);
        if (in_fd >= 0) posix_spawn_file_actions_adddup2(&fa, in_fd, 0);
        else posix_spawn_file_actions_addopen(&fa, 0, "/dev/null", O_RDONLY, 0);
        posix_spawn_file_actions_adddup2(&fa, out_fd, 1);
        if (close_fd >= 0) posix_spawn_file_actions_addclose(&fa, close_fd);
        posix_spawnattr_t at;
        posix_spawnattr_init(&at);
        sigset_t none, def;
        sigemptyset(&none);
        sigemptyset(&def);
        for (int sg : {SIGTERM, SIGINT, SIGHUP, SIGCHLD, SIGPIPE}) sigaddset(&def, sg);
        posix_spawnattr_setsigmask(&at, &none);
        posix_spawnattr_setsigdefault(&at, &def);
        posix_spawnattr_setflags(&at, POSIX_SPAWN_SETSIGMASK | POSIX_SPAWN_SETSIGDEF);
        std::vector<char*> av;
        for (auto& s : args) av.push_back(const_cast<char*>(s.c_str()));
        av.push_back(nullptr);
        const int rc = posix_spawnp(&pid, av[0], &fa, &at, av.data(), environ);
        posix_spawn_file_actions_destroy(&fa);
        posix_spawnattr_destroy(&at);
        return rc == 0;
    }

    static void reap(pid_t& pid, double wait_s) {
        if (pid <= 0) return;
        const double end = mono() + wait_s;
        int st = 0;
        while (::waitpid(pid, &st, WNOHANG) == 0) {
            if (mono() > end) {
                ::kill(pid, SIGKILL);
                ::waitpid(pid, &st, 0);
                break;
            }
            std::this_thread::sleep_for(std::chrono::milliseconds(20));
        }
        pid = -1;
    }

    // One line from the helper, without its newline, within timeout_s.
    bool read_line(std::string& line, double timeout_s) {
        const double end = mono() + timeout_s;
        for (;;) {
            auto nl = hbuf_.find('\n');
            if (nl != std::string::npos) {
                line = hbuf_.substr(0, nl);
                hbuf_.erase(0, nl + 1);
                return true;
            }
            const double left = end - mono();
            if (left <= 0) return false;
            pollfd p{from_helper_, POLLIN, 0};
            const int r = ::poll(&p, 1, static_cast<int>(left * 1000) + 1);
            if (r < 0 && errno == EINTR) continue;
            if (r <= 0) return false;
            char c[512];
            const ssize_t k = ::read(from_helper_, c, sizeof c);
            if (k < 0 && errno == EINTR) continue;
            if (k <= 0) return false;
            hbuf_.append(c, static_cast<size_t>(k));
            if (hbuf_.size() > 4096) return false;
        }
    }

    // Under no lock: one chunk arrived (arrival at its end).
    void push(const int16_t* s, size_t n, double arrival) {
        std::lock_guard<std::mutex> lk(m_);
        buf_.insert(buf_.end(), s, s + n);
        produced_ += n;
        anchors_.emplace_back(arrival, arrival - static_cast<double>(produced_) / RATE);
        while (!anchors_.empty() && anchors_.front().first < arrival - ANCHOR_WINDOW_S) anchors_.pop_front();
        // A reader far behind (no visit running): keep the newest minute only.
        const size_t cap = static_cast<size_t>(60 * RATE);
        if (buf_.size() > cap) {
            const size_t drop = buf_.size() - cap;
            buf_.erase(buf_.begin(), buf_.begin() + static_cast<long>(drop));
            first_ += drop;
        }
        grew_ = true;
        cv_.notify_all();
    }

    bool start_audio(std::string& err) {
        audio_started_ = true;
        if (!o_.files.empty()) {
            producer_ = std::thread([this] { file_producer(); });
            return true;
        }
        std::vector<std::string> argv = {"arecord", "-q", "-D", o_.device, "-f", "S16_LE", "-r", "48000", "-c", "1",
                                         "--buffer-time=2000000", "--period-time=10000", "-t", "raw"};
        int p[2];
        if (::pipe(p)) { err = "cat-audio: pipe failed"; return false; }
        if (!spawn(argv, -1, p[1], p[0], arecord_pid_)) {
            ::close(p[0]);
            ::close(p[1]);
            err = "cat-audio: arecord did not start";
            return false;
        }
        ::close(p[1]);
        audio_fd_ = p[0];
        producer_ = std::thread([this] { pipe_producer(); });
        return true;
    }

    void pipe_producer() {
        std::vector<int16_t> s(4800);
        uint8_t odd = 0;
        bool have_odd = false;
        std::vector<uint8_t> raw(9600 + 1);
        while (!stop_) {
            pollfd p{audio_fd_, POLLIN, 0};
            if (::poll(&p, 1, 200) <= 0) continue;
            size_t off = 0;
            if (have_odd) raw[off++] = odd;
            const ssize_t k = ::read(audio_fd_, raw.data() + off, 9600);
            if (k < 0 && errno == EINTR) continue;
            if (k < 0) {
                const std::string e = std::strerror(errno);
                std::lock_guard<std::mutex> lk(m_);
                why_ = "the audio pipe failed: " + e;
                break;
            }
            if (k == 0) {
                if (!stop_) {
                    const std::string why = arecord_status();
                    std::lock_guard<std::mutex> lk(m_);
                    why_ = why;
                }
                break;
            }
            const size_t total = off + static_cast<size_t>(k), m = total / 2;
            have_odd = total % 2;
            if (have_odd) odd = raw[total - 1];
            s.resize(m);
            std::memcpy(s.data(), raw.data(), m * 2);
            if (m) push(s.data(), m, mono());
        }
        std::lock_guard<std::mutex> lk(m_);
        ended_ = true;
        grew_ = true;
        cv_.notify_all();
    }

    // What became of arecord after its pipe reached EOF, waiting up to 1 s for it to exit. It is not reaped here:
    // close() reaps it.
    std::string arecord_status() {
        const double end = mono() + 1.0;
        for (;;) {
            siginfo_t si;
            std::memset(&si, 0, sizeof si);
            if (::waitid(P_PID, static_cast<id_t>(arecord_pid_), &si, WEXITED | WNOHANG | WNOWAIT) == 0 && si.si_pid) {
                char b[120];
                if (si.si_code == CLD_EXITED)
                    std::snprintf(b, sizeof b, "arecord exited %d (its own message, if any, is above)", si.si_status);
                else
                    std::snprintf(b, sizeof b, "arecord was killed by signal %d", si.si_status);
                return b;
            }
            if (stop_ || mono() > end) return "arecord's audio pipe reached EOF while arecord still runs";
            std::this_thread::sleep_for(std::chrono::milliseconds(20));
        }
    }

    void file_producer() {
        const double start = mono();
        uint64_t done = 0;
        std::vector<int16_t> s;
        while (!stop_) {
            const uint64_t due = static_cast<uint64_t>((mono() - start) * RATE);
            if (due > done) {
                long long dial;
                {
                    std::lock_guard<std::mutex> lk(m_);
                    dial = dial_;
                }
                auto it = file_audio_.find(dial);
                s.assign(due - done, 0);
                if (it != file_audio_.end())
                    for (uint64_t k = done; k < due && k < it->second.size(); ++k) s[k - done] = it->second[k];
                push(s.data(), s.size(), start + static_cast<double>(due) / RATE);
                done = due;
            }
            std::this_thread::sleep_for(std::chrono::milliseconds(5));
        }
        std::lock_guard<std::mutex> lk(m_);
        ended_ = true;
        grew_ = true;
        cv_.notify_all();
    }

    Options o_;
    Ready ready_;
    pid_t helper_pid_ = -1, arecord_pid_ = -1;
    int to_helper_ = -1, from_helper_ = -1, audio_fd_ = -1;
    std::string hbuf_, last_answer_;
    double last_cat_s_ = 0, mono0_ = 0, unix0_ = 0;
    bool audio_started_ = false;
    std::atomic<bool> stop_{false};
    std::thread producer_;
    std::map<long long, std::vector<int16_t>> file_audio_;

    std::mutex m_;
    std::condition_variable cv_;
    std::deque<int16_t> buf_;
    std::deque<std::pair<double, double>> anchors_;  // (arrival, its candidate for sample 0's time)
    uint64_t first_ = 0, produced_ = 0;              // stream index of buf_.front(); samples produced
    unsigned long long tunes_ = 0, discarded_ = 0;
    long long dial_ = 0;
    double ready_at_ = 0;
    bool discarding_ = false, ended_ = false, grew_ = false;
    std::string why_;  // why the audio ended
};

}  // namespace cat
}  // namespace gale
