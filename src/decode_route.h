// SPDX-License-Identifier: GPL-3.0-or-later
//
// Decode routing: the station decodes first, a big brain takes the overflow, and nothing
// is shed (docs/decode-routing.md).
//
// The pieces here know GALF frames (engine_proto.h) and nothing of what makes them: a
// front end that cuts channels from the RSP2 (ale-scan) uses them now, and any other front
// end that sends a job as VISIT, AUDIO..., END frames (gale-rx's one channel) can use them
// the same way.
//
//   Hysteresis   when to hand new work to the overflow engine and when to take it back,
//                from a measured backlog (seconds of audio sent and not yet acknowledged)
//   WordLedger   every word printed, so a word two engines both decode is printed once
//   SpoolWriter  a job's frames to disk when no engine can take them now: the store first,
//                its fallback when a write there fails
//   Spool*       the jobs on disk, oldest first, for the drainer
//   Link         one GALF connection to an engine (connect, HELLO, probe, frames, reader)
//   Drainer      sends spooled jobs, one at a time, to the engine the router names, and
//                deletes a job only when the engine has finished it (every word printed)
//   FileSink     results coming back (FILE frames): written, checked (size, sha256),
//                synced and renamed into the store before FILE_ACK, so the engine may
//                delete its copy
//   VerdictShipper  closed captures the station's own engine set aside (STEM.offload)
//                go to the overflow engine for their modem verdicts
//
// Each says what it does in one stderr line per event that matters; none of them waits on
// the radio's thread.

#pragma once

#include "engine_proto.h"
#include "sha256.h"

#include <algorithm>
#include <atomic>
#include <chrono>
#include <cinttypes>
#include <cmath>
#include <condition_variable>
#include <cstdio>
#include <cstring>
#include <deque>
#include <dirent.h>
#include <fcntl.h>
#include <functional>
#include <map>
#include <memory>
#include <mutex>
#include <poll.h>
#include <set>
#include <string>
#include <sys/file.h>
#include <sys/stat.h>
#include <thread>
#include <unistd.h>
#include <vector>

namespace gale {
namespace route {

inline double mono_s() {
    return std::chrono::duration<double>(std::chrono::steady_clock::now().time_since_epoch()).count();
}
inline double unix_s() {
    return std::chrono::duration<double>(std::chrono::system_clock::now().time_since_epoch()).count();
}

// ---- when to overflow --------------------------------------------------------------

struct Params {
    double hand_off_s = 30;         // backlog above this ...
    double hand_off_sustain_s = 60; // ... for this long: new work goes to the overflow engine
    double return_s = 5;            // backlog below this ...
    double return_sustain_s = 120;  // ... for this long: new work comes back to the station
    double hard_s = 120;            // backlog above this: hand off at once, and spool
};

// Fed the station engine's backlog (seconds of audio sent to it and not yet acknowledged)
// with a monotonic time; says when the state changes. Two thresholds and two sustain times:
// a single heavy window, or a backlog that hovers at one threshold, does not flap.
class Hysteresis {
public:
    explicit Hysteresis(Params p = {}) : p_(p) {}
    // +1: hand off now; -1: return now; 0: no change. why() says why, for the log line.
    int update(double t, double backlog_s) {
        last_ = backlog_s;
        if (!on_) {
            below_since_ = -1;
            if (backlog_s > p_.hard_s) return turn(true, t, "above the hard limit");
            if (backlog_s > p_.hand_off_s) {
                if (above_since_ < 0) above_since_ = t;
                if (t - above_since_ >= p_.hand_off_sustain_s) return turn(true, t, "sustained");
            } else {
                above_since_ = -1;
            }
        } else {
            above_since_ = -1;
            if (backlog_s < p_.return_s) {
                if (below_since_ < 0) below_since_ = t;
                if (t - below_since_ >= p_.return_sustain_s) return turn(false, t, "sustained");
            } else {
                below_since_ = -1;
            }
        }
        return 0;
    }
    bool on() const { return on_; }
    const std::string& why() const { return why_; }
    const Params& params() const { return p_; }

private:
    int turn(bool on, double t, const char* how) {
        char b[160];
        if (on && std::strcmp(how, "sustained") == 0)
            std::snprintf(b, sizeof b, "station backlog %.1f s > %.0f s for %.0f s", last_, p_.hand_off_s,
                          p_.hand_off_sustain_s);
        else if (on)
            std::snprintf(b, sizeof b, "station backlog %.1f s > %.0f s (hard limit, at once)", last_, p_.hard_s);
        else
            std::snprintf(b, sizeof b, "station backlog %.1f s < %.0f s for %.0f s", last_, p_.return_s,
                          p_.return_sustain_s);
        why_ = b;
        on_ = on;
        above_since_ = below_since_ = -1;
        since_ = t;
        return on ? 1 : -1;
    }
    static std::string fmt(double v) {
        char b[32];
        std::snprintf(b, sizeof b, "%.0f", v);
        return b;
    }
    Params p_;
    bool on_ = false;
    double above_since_ = -1, below_since_ = -1, since_ = 0, last_ = 0;
    std::string why_;
};

// ---- words printed once ------------------------------------------------------------

// A word is (channel kHz, UTC of its start). Two decodes of the same word, by two engines
// or by an engine and the decoders here, start within half a word of each other; two
// different words on one channel never do (a word is 392 ms).
class WordLedger {
public:
    static constexpr double SLOT_S = 0.196;
    // True (and noted) when the word is new; false when it was printed already.
    bool claim(double khz, double ut) {
        std::lock_guard<std::mutex> lk(m_);
        const long long k = key(khz);
        auto& v = by_[k];
        for (double u : v)
            if (std::fabs(u - ut) < SLOT_S) return false;
        v.push_back(ut);
        order_.emplace_back(k, ut);
        while (order_.size() > MAX) {
            auto& f = order_.front();
            auto& w = by_[f.first];
            auto it = std::find(w.begin(), w.end(), f.second);
            if (it != w.end()) w.erase(it);
            if (w.empty()) by_.erase(f.first);
            order_.pop_front();
        }
        return true;
    }
    bool seen(double khz, double ut) const {
        std::lock_guard<std::mutex> lk(m_);
        auto it = by_.find(key(khz));
        if (it == by_.end()) return false;
        for (double u : it->second)
            if (std::fabs(u - ut) < SLOT_S) return true;
        return false;
    }
    // "khz" and "unix" of a word's JSON line; false when either is missing.
    static bool fields(const std::string& j, double& khz, double& ut) {
        auto f = [&](const char* k, double& v) {
            auto p = j.find(k);
            if (p == std::string::npos) return false;
            v = std::atof(j.c_str() + p + std::strlen(k));
            return true;
        };
        return f("\"khz\":", khz) && f("\"unix\":", ut);
    }

private:
    static constexpr size_t MAX = 200000;
    static long long key(double khz) { return std::llround(khz * 1000); }  // Hz
    mutable std::mutex m_;
    std::map<long long, std::vector<double>> by_;
    std::deque<std::pair<long long, double>> order_;
};

// ---- small file helpers --------------------------------------------------------------

// Every fsync goes through these, counted, so a test can see that each one happens.
inline std::atomic<uint64_t>& fsync_count() {
    static std::atomic<uint64_t> n{0};
    return n;
}
inline std::atomic<uint64_t>& fsync_dir_count() {
    static std::atomic<uint64_t> n{0};
    return n;
}
inline bool fsync_fd(int fd) {
    ++fsync_count();
    return ::fsync(fd) == 0;
}
inline std::string& fsync_dir_last() {  // the last directory synced (for the tests)
    static std::string d;
    return d;
}
inline bool fsync_dir(const std::string& dir) {
    int fd = ::open(dir.c_str(), O_RDONLY | O_DIRECTORY | O_CLOEXEC);
    if (fd < 0) return false;
    ++fsync_dir_count();
    {
        static std::mutex m;
        std::lock_guard<std::mutex> lk(m);
        fsync_dir_last() = dir;
    }
    const bool ok = ::fsync(fd) == 0;
    ::close(fd);
    return ok;
}

// A capture's files share its stem: STEM.wav, STEM.json, STEM.modems.json, STEM.m110a.1.bin,
// STEM.done. A capture name is "YYYYMMDDTHHMMSSZ_TAG" and its tag may hold a dot ("7000.0kHz"),
// so the stem is that much when the name has that form, and ".dupN" after it is part of it
// (STEM.dup2.* is another capture than STEM.*); otherwise everything before the last dot.
// split_stem gives (stem, the rest with its leading dot).
inline std::pair<std::string, std::string> split_stem(const std::string& n) {
    auto u = n.find('_');
    if (n.size() > 17 && u == 16 && n[8] == 'T' && n[15] == 'Z') {
        auto k = n.find("kHz", u);
        if (k != std::string::npos) {
            size_t e = k + 3;
            if (n.compare(e, 4, ".dup") == 0) {
                size_t q = e + 4;
                while (q < n.size() && n[q] >= '0' && n[q] <= '9') ++q;
                if (q > e + 4 && (q == n.size() || n[q] == '.')) e = q;
            }
            return {n.substr(0, e), n.substr(e)};
        }
    }
    auto d = n.rfind('.');
    if (d == std::string::npos || d == 0) return {n, ""};
    return {n.substr(0, d), n.substr(d)};
}
inline bool mkdirs(const std::string& d) {
    std::string cur;
    for (size_t i = 0; i <= d.size(); ++i) {
        if (i == d.size() || d[i] == '/') {
            if (!cur.empty()) ::mkdir(cur.c_str(), 0755);
        }
        if (i < d.size()) cur += d[i];
    }
    struct stat st;
    return ::stat(d.c_str(), &st) == 0 && S_ISDIR(st.st_mode);
}
inline std::vector<std::string> list_dir(const std::string& dir) {
    std::vector<std::string> v;
    if (DIR* d = ::opendir(dir.c_str())) {
        while (dirent* e = ::readdir(d)) {
            std::string n = e->d_name;
            if (n != "." && n != "..") v.push_back(n);
        }
        ::closedir(d);
    }
    std::sort(v.begin(), v.end());
    return v;
}
inline bool ends_with(const std::string& s, const std::string& t) {
    return s.size() >= t.size() && s.compare(s.size() - t.size(), t.size(), t) == 0;
}
inline bool file_exists(const std::string& p) {
    struct stat st;
    return ::stat(p.c_str(), &st) == 0;
}
inline double file_mtime(const std::string& p) {
    struct stat st;
    return ::stat(p.c_str(), &st) == 0 ? static_cast<double>(st.st_mtime) : 0;
}
inline uint64_t file_size(const std::string& p) {
    struct stat st;
    return ::stat(p.c_str(), &st) == 0 ? static_cast<uint64_t>(st.st_size) : 0;
}

// ---- the spool -----------------------------------------------------------------------
//
// A job is one visit's frames, as they would have gone to an engine. On disk:
// JOB.pNN.galf (closed) or JOB.pNN.galf.part (being written, or left by a crash), in the
// spool directory or its fallback. NN counts from 00; a new part starts when a write fails
// and the job goes on in the fallback. Each record is u64 seq then one frame (12-byte
// header, payload); a reader skips a record whose seq it has had (a part written again in
// the fallback after a failed write repeats its last records) and stops a part at a
// record cut short. JOB sorts by its start: "j" + 13-digit unix ms + "-" + a tag.
// JOB.words lists the words printed from it ("khz unix" per line): a job sent again after
// a link loss or a restart prints none of them twice.

// A spool record that is not a frame for the engine: f64 UTC. The drainer prints none of the
// job's words that start before it (decoded already, by the engine the job was cut from: the
// job's first seconds are a lead-in for its decoders).
constexpr uint32_t SPOOL_CUT = 0x1000;

class SpoolWriter {
public:
    SpoolWriter(std::string dir, std::string fallback) : dir_(std::move(dir)), fb_(std::move(fallback)) {
        th_ = std::thread([this] { run(); });
    }
    // Destroy only after stopped_within() said yes: a write blocked on a hung store would
    // block the join. ale-scan leaks a writer that did not stop in time, and exits.
    ~SpoolWriter() {
        request_stop();
        if (th_.joinable()) th_.join();
    }
    void request_stop() {
        {
            std::lock_guard<std::mutex> lk(m_);
            stop_ = true;
        }
        cv_.notify_all();
    }
    // After request_stop(): true once the writer thread has ended, within timeout_s.
    bool stopped_within(double timeout_s) {
        std::unique_lock<std::mutex> lk(m_);
        return done_cv_.wait_for(lk, std::chrono::duration<double>(timeout_s), [&] { return ended_; });
    }
    // Both the spool and its fallback failed: nothing more is spooled (frames given are
    // dropped, memory stays bounded); ale-scan decodes here instead.
    bool broken() const { return broken_.load(); }
    // A word printed from this job's visit by ale-scan's own decoders: noted in JOB.words
    // (synced), so the drain, even after a restart, does not print it again.
    void note_word(const std::string& job, double khz, double ut) {
        proto::Out o;
        o.put<double>(khz);
        o.put<double>(ut);
        put({job, 3, 0, o.b});
    }
    static std::string job_name(const std::string& tag) {
        char b[64];
        std::snprintf(b, sizeof b, "j%013lld-", static_cast<long long>(unix_s() * 1000));
        return b + tag;
    }
    void begin(const std::string& job) { put({job, 0, 0, {}}); }
    void frame(const std::string& job, uint32_t type, std::vector<uint8_t> payload) {
        put({job, 1, type, std::move(payload)});
    }
    void end(const std::string& job) { put({job, 2, 0, {}}); }
    // Wait until everything given so far is on disk (or failed to be), at most timeout_s.
    bool flush(double timeout_s) {
        std::unique_lock<std::mutex> lk(m_);
        return done_cv_.wait_for(lk, std::chrono::duration<double>(timeout_s), [&] { return q_.empty() && !busy_; });
    }
    size_t open_jobs() const {
        std::lock_guard<std::mutex> lk(m_);
        return open_;
    }
    bool in_fallback() const { return use_fb_.load(); }
    // Test: the next record write fails as on a device that has gone.
    void fail_next_write() { inject_ = true; }
    const std::string& dir() const { return dir_; }
    const std::string& fallback() const { return fb_; }

private:
    struct Item {
        std::string job;
        int what;  // 0 begin, 1 frame, 2 end, 3 a word printed
        uint32_t type;
        std::vector<uint8_t> payload;
    };
    struct Job {
        FILE* f = nullptr;
        std::string path;  // the .part being written
        int part = 0;
        uint64_t seq = 0;
        double synced = 0;
        std::deque<std::vector<uint8_t>> since_sync;  // records written since the last fsync
        std::string words;  // JOB.words, beside the job's first part
    };
    void put(Item it) {
        if (broken_) return;
        {
            std::lock_guard<std::mutex> lk(m_);
            if (it.what == 0) ++open_;
            q_.push_back(std::move(it));
        }
        cv_.notify_all();
    }
    std::string here() const { return use_fb_ ? fb_ : dir_; }
    std::string part_path(const std::string& job, int part) const {
        char b[16];
        std::snprintf(b, sizeof b, ".p%02d.galf", part);
        return here() + "/" + job + b + ".part";
    }
    bool open_part(const std::string& name, Job& j) {
        mkdirs(here());
        j.path = part_path(name, j.part);
        j.f = std::fopen(j.path.c_str(), "wbe");
        return j.f != nullptr;
    }
    bool write_rec(Job& j, const std::vector<uint8_t>& rec) {
        if (inject_.exchange(false)) {
            // Half the record reaches the file, as a write cut off by a failing device.
            if (j.f) std::fwrite(rec.data(), 1, rec.size() / 2, j.f), std::fflush(j.f);
            errno = EIO;
            return false;
        }
        return j.f && std::fwrite(rec.data(), 1, rec.size(), j.f) == rec.size();
    }
    bool sync(Job& j) {
        if (!j.f || std::fflush(j.f) != 0 || !fsync_fd(::fileno(j.f))) return false;
        j.since_sync.clear();
        j.synced = mono_s();
        return true;
    }
    // A write here failed: the rest of every open job goes to the fallback, from the
    // records not known to be on disk.
    void fail_over(const std::string& why) {
        if (use_fb_) {
            // The fallback failed too: stop spooling (one line), drop what waits.
            if (!broken_.exchange(true)) {
                std::fprintf(stderr, "ale-scan: spool: cannot write the fallback %s either (%s); nothing more is "
                                     "spooled, visits are decoded here\n", fb_.c_str(), why.c_str());
                std::lock_guard<std::mutex> lk(m_);
                q_.clear();
            }
            for (auto& [name, j] : jobs_) {
                if (j.f) std::fclose(j.f);
                j.f = nullptr;
                j.since_sync.clear();
            }
            return;
        }
        use_fb_ = true;
        std::fprintf(stderr, "ale-scan: spool: cannot write %s (%s); spooling to %s from now on\n", dir_.c_str(),
                     why.c_str(), fb_.c_str());
        for (auto& [name, j] : jobs_) {
            // A part that was never created leaves no gap: the fallback takes its number.
            if (j.f) {
                std::fclose(j.f);  // on the failed device: errors ignored
                ++j.part;
            }
            j.f = nullptr;
            if (!open_part(name, j)) {
                fail_over(std::strerror(errno));  // the fallback will not take it either: broken
                return;
            }
            for (auto& r : j.since_sync) write_rec(j, r);
        }
    }
    void handle(Item& it) {
        if (broken_) return;
        if (it.what == 0) {
            Job j;
            if (!open_part(it.job, j)) {
                jobs_[it.job] = std::move(j);
                fail_over(std::strerror(errno));
                if (broken_) return;
                Job& k = jobs_[it.job];
                k.words = here() + "/" + it.job + ".words";
                return;
            }
            j.synced = mono_s();
            j.words = here() + "/" + it.job + ".words";
            jobs_[it.job] = std::move(j);
            return;
        }
        auto f = jobs_.find(it.job);
        if (it.what == 3) {
            // A word may come after the job's end (the decoders here finish the visit later):
            // it goes in the closed job's list, while the job is still there to drain.
            std::string wpath;
            if (f != jobs_.end()) {
                wpath = f->second.words;
            } else {
                auto c = closed_.find(it.job);
                if (c == closed_.end()) return;
                const std::string dir = c->second.substr(0, c->second.rfind('/'));
                bool parts = false;
                for (auto& n : list_dir(dir)) parts = parts || n.compare(0, it.job.size() + 2, it.job + ".p") == 0;
                if (!parts) return;  // drained already: nothing left to print it twice
                wpath = c->second;
            }
            double khz, ut;
            std::memcpy(&khz, it.payload.data(), 8);
            std::memcpy(&ut, it.payload.data() + 8, 8);
            FILE* w = std::fopen(wpath.c_str(), "ae");
            if (!w) w = std::fopen((here() + "/" + it.job + ".words").c_str(), "ae");
            if (w) {
                std::fprintf(w, "%.3f %.3f\n", khz, ut);
                std::fflush(w);
                fsync_fd(::fileno(w));
                std::fclose(w);
            }
            return;
        }
        if (f == jobs_.end()) return;
        Job& j = f->second;
        if (it.what == 1) {
            std::vector<uint8_t> rec(8 + 12 + it.payload.size());
            const uint64_t seq = ++j.seq;
            const uint32_t h[3] = {proto::MAGIC, it.type, static_cast<uint32_t>(it.payload.size())};
            std::memcpy(rec.data(), &seq, 8);
            std::memcpy(rec.data() + 8, h, 12);
            if (!it.payload.empty()) std::memcpy(rec.data() + 20, it.payload.data(), it.payload.size());
            j.since_sync.push_back(std::move(rec));
            if (!j.f || !write_rec(j, j.since_sync.back())) {
                fail_over(j.f ? std::strerror(errno) : "no file");
                return;
            }
            if (mono_s() - j.synced >= 2.0 && !sync(j)) fail_over("fsync failed");
            return;
        }
        // end: synced, closed and renamed, so the drainer may take it.
        if (!sync(j)) {
            fail_over("fsync failed");
            if (!sync(j)) std::fprintf(stderr, "ale-scan: spool: job %s not closed cleanly\n", it.job.c_str());
        }
        if (j.f) std::fclose(j.f);
        j.f = nullptr;
        const std::string fin = j.path.substr(0, j.path.size() - 5);
        if (std::rename(j.path.c_str(), fin.c_str()) != 0)
            std::fprintf(stderr, "ale-scan: spool: cannot close job %s: %s\n", it.job.c_str(), std::strerror(errno));
        fsync_dir(here());
        closed_[it.job] = j.words;
        closed_order_.push_back(it.job);
        while (closed_order_.size() > 256) {
            closed_.erase(closed_order_.front());
            closed_order_.pop_front();
        }
        jobs_.erase(f);
        std::lock_guard<std::mutex> lk(m_);
        --open_;
    }
    void run() {
        for (;;) {
            Item it;
            {
                std::unique_lock<std::mutex> lk(m_);
                cv_.wait(lk, [&] { return stop_ || !q_.empty(); });
                if (q_.empty()) {
                    ended_ = true;
                    lk.unlock();
                    done_cv_.notify_all();
                    return;
                }
                it = std::move(q_.front());
                q_.pop_front();
                busy_ = true;
            }
            handle(it);
            {
                std::lock_guard<std::mutex> lk(m_);
                busy_ = false;
            }
            done_cv_.notify_all();
        }
    }
    std::string dir_, fb_;
    std::atomic<bool> use_fb_{false}, inject_{false}, broken_{false};
    mutable std::mutex m_;
    std::condition_variable cv_, done_cv_;
    std::deque<Item> q_;
    bool busy_ = false, stop_ = false, ended_ = false;
    size_t open_ = 0;
    std::map<std::string, Job> jobs_;  // the writer thread's
    std::map<std::string, std::string> closed_;  // job -> its JOB.words, for words noted after its end
    std::deque<std::string> closed_order_;
    std::thread th_;
};

struct SpoolJob {
    std::string name;
    std::vector<std::string> parts;  // full paths, in part order
    std::string words;               // JOB.words, in the first part's directory (the drainer adds here)
    std::vector<std::string> all_words;  // JOB.words in every spool directory (all are read)
};

// Parts left as .part by a process that is gone (a crash, a kill): closed as they are, so
// their jobs drain. Only at start, before any writer runs. Returns how many.
inline int adopt_orphans(const std::vector<std::string>& dirs) {
    int n = 0;
    for (auto& d : dirs)
        for (auto& f : list_dir(d))
            if (ends_with(f, ".galf.part")) {
                const std::string p = d + "/" + f;
                if (std::rename(p.c_str(), p.substr(0, p.size() - 5).c_str()) == 0) ++n;
            }
    return n;
}

// Closed jobs, oldest first. A job is ready when its parts run 00..NN with no gap and the
// last is closed (.galf); earlier parts may be .part (left on a device that failed).
inline std::vector<SpoolJob> list_jobs(const std::vector<std::string>& dirs) {
    struct P { std::string path; bool closed; };
    std::map<std::string, std::map<int, P>> jobs;
    for (auto& d : dirs)
        for (auto& f : list_dir(d)) {
            bool closed = ends_with(f, ".galf"), part = ends_with(f, ".galf.part");
            if (!closed && !part) continue;
            auto p = f.rfind(".p", f.size() - (closed ? 5 : 10));
            if (p == std::string::npos) continue;
            const std::string name = f.substr(0, p);
            const int num = std::atoi(f.c_str() + p + 2);
            jobs[name][num] = {d + "/" + f, closed};
        }
    std::vector<SpoolJob> v;
    for (auto& [name, parts] : jobs) {
        if (parts.empty() || !parts.rbegin()->second.closed) continue;
        bool gap = false;
        int want = 0;
        SpoolJob j;
        j.name = name;
        for (auto& [num, p] : parts) {
            if (num != want++) { gap = true; break; }
            j.parts.push_back(p.path);
        }
        if (gap) continue;
        const std::string d0 = j.parts[0].substr(0, j.parts[0].rfind('/'));
        j.words = d0 + "/" + name + ".words";
        for (auto& d : dirs) j.all_words.push_back(d + "/" + name + ".words");
        v.push_back(std::move(j));
    }
    return v;  // map order: names sort by start
}

// Every frame of a job, in order, each once. False when no part could be read; *all_read
// (when given) says whether every part could be opened.
inline bool read_job(const SpoolJob& j, const std::function<void(uint32_t, std::vector<uint8_t>&)>& f,
                     bool* all_read = nullptr) {
    uint64_t last = 0;
    bool any = false;
    if (all_read) *all_read = true;
    std::vector<uint8_t> payload;
    for (auto& p : j.parts) {
        FILE* in = std::fopen(p.c_str(), "rbe");
        if (!in) {
            if (all_read) *all_read = false;
            continue;
        }
        any = true;
        for (;;) {
            uint64_t seq;
            uint32_t h[3];
            if (std::fread(&seq, 8, 1, in) != 1 || std::fread(h, 12, 1, in) != 1) break;
            if (h[0] != proto::MAGIC || h[2] > (64u << 20)) break;
            payload.resize(h[2]);
            if (h[2] && std::fread(payload.data(), 1, h[2], in) != h[2]) break;  // cut short: the part ends here
            if (seq <= last) continue;
            last = seq;
            f(h[1], payload);
        }
        std::fclose(in);
    }
    return any;
}

inline void remove_job(const SpoolJob& j) {
    for (auto& p : j.parts) ::unlink(p.c_str());
    for (auto& w : j.all_words) ::unlink(w.c_str());
}

// A job the engines will not take: its files go to DIR/bad/ beside them, out of the drain.
inline void set_aside(const SpoolJob& j, const char* why) {
    for (auto& p : j.parts) {
        const std::string d = p.substr(0, p.rfind('/')), bad = d + "/bad";
        mkdirs(bad);
        std::rename(p.c_str(), (bad + p.substr(p.rfind('/'))).c_str());
    }
    for (auto& w : j.all_words) {
        const std::string d = w.substr(0, w.rfind('/'));
        if (file_exists(w)) {
            mkdirs(d + "/bad");
            std::rename(w.c_str(), (d + "/bad" + w.substr(w.rfind('/'))).c_str());
        }
    }
    std::fprintf(stderr, "ale-scan: spool: job %s set aside in bad/ (%s)\n", j.name.c_str(), why);
}

// At start, after adopt_orphans: a job with no VISIT (a crash before its first frame was on
// disk) holds nothing to decode and is removed. Returns how many.
inline int drop_empty_jobs(const std::vector<std::string>& dirs) {
    int n = 0;
    for (auto& j : list_jobs(dirs)) {
        bool visit = false, all = true;
        read_job(j, [&](uint32_t t, std::vector<uint8_t>&) { visit = visit || t == proto::VISIT; }, &all);
        if (!all) {  // a job that cannot be read is not known to be empty: it stays
            std::fprintf(stderr, "ale-scan: spool: job %s cannot be read (%s); left where it is\n", j.name.c_str(),
                         std::strerror(errno));
            continue;
        }
        if (!visit) {
            remove_job(j);
            ++n;
        }
    }
    return n;
}

// At start: jobs set aside in DIR/bad/ by an earlier run go back to the drain, once more
// (an engine that refused them may be fixed since). Returns how many files moved.
inline int requeue_bad(const std::vector<std::string>& dirs) {
    int n = 0;
    for (auto& d : dirs)
        for (auto& f : list_dir(d + "/bad"))
            if (std::rename((d + "/bad/" + f).c_str(), (d + "/" + f).c_str()) == 0) ++n;
    return n;
}

// ---- results coming back ---------------------------------------------------------------

struct FileMsg {
    uint8_t kind = 0;
    std::string name;
    uint64_t total = 0, offset = 0;
    bool last = false;
    std::string sha;  // hex, on the last chunk
    const uint8_t* data = nullptr;
    size_t n = 0;
};

inline std::vector<uint8_t> file_frame(uint8_t kind, const std::string& name, uint64_t total, uint64_t offset,
                                       bool last, const std::string& sha, const uint8_t* data, size_t n) {
    proto::Out o;
    o.put<uint8_t>(kind);
    o.put<uint16_t>(static_cast<uint16_t>(name.size()));
    o.bytes(name.data(), name.size());
    o.put<uint64_t>(total);
    o.put<uint64_t>(offset);
    o.put<uint8_t>(last ? 1 : 0);
    if (last) o.bytes(sha.data(), 64);
    if (n) o.bytes(data, n);
    return o.b;
}
inline bool parse_file(const std::vector<uint8_t>& b, FileMsg& m) {
    proto::In in{b.data(), b.size()};
    m.kind = in.get<uint8_t>();
    uint16_t len = in.get<uint16_t>();
    if (!in.ok || in.left < len) return false;
    m.name.assign(reinterpret_cast<const char*>(in.p), len);
    in.p += len;
    in.left -= len;
    m.total = in.get<uint64_t>();
    m.offset = in.get<uint64_t>();
    m.last = in.get<uint8_t>() != 0;
    if (!in.ok) return false;
    if (m.last) {
        if (in.left < 64) return false;
        m.sha.assign(reinterpret_cast<const char*>(in.p), 64);
        in.p += 64;
        in.left -= 64;
    }
    m.data = in.p;
    m.n = in.left;
    return proto::plain_name(m.name);
}
inline std::vector<uint8_t> file_ack(uint8_t kind, const std::string& name, bool ok) {
    proto::Out o;
    o.put<uint8_t>(kind);
    o.put<uint16_t>(static_cast<uint16_t>(name.size()));
    o.bytes(name.data(), name.size());
    o.put<uint8_t>(ok ? 1 : 0);
    return o.b;
}
inline bool parse_file_ack(const std::vector<uint8_t>& b, uint8_t& kind, std::string& name, bool& ok) {
    proto::In in{b.data(), b.size()};
    kind = in.get<uint8_t>();
    uint16_t len = in.get<uint16_t>();
    if (!in.ok || in.left < len) return false;
    name.assign(reinterpret_cast<const char*>(in.p), len);
    in.p += len;
    in.left -= len;
    ok = in.get<uint8_t>() != 0;
    return in.ok;
}

// Send one file as FILE frames through send (which sends one frame; false: the link
// failed). The sha256 is taken as the file is read.
inline bool send_file(uint8_t kind, const std::string& path, const std::string& name,
                      const std::function<bool(uint32_t, const std::vector<uint8_t>&)>& send) {
    FILE* f = std::fopen(path.c_str(), "rbe");
    if (!f) return false;
    const uint64_t total = file_size(path);
    Sha256 h;
    std::vector<uint8_t> buf(proto::FILE_CHUNK);
    uint64_t off = 0;
    bool ok = true;
    for (;;) {
        size_t k = std::fread(buf.data(), 1, buf.size(), f);
        if (std::ferror(f)) { ok = false; break; }
        h.update(buf.data(), k);
        const bool last = off + k >= total || std::feof(f);
        const std::string sha = last ? h.hex() : std::string();
        if (!send(proto::FILE, file_frame(kind, name, total, off, last, sha, buf.data(), k))) { ok = false; break; }
        off += k;
        if (last) break;
    }
    std::fclose(f);
    return ok;
}

// A directory's .dupmap. A capture is (source, stem): "station" (the station's own; a
// verdict job's results are for it), "remote" (the overflow engine's, returned), "job" (a
// verdict job's own files, on the overflow engine). A capture whose stem another capture
// owns (its audio or sidecar is there, or another source's entry holds that N) goes in as
// STEM.dupN.*, N the first free; the choice is kept as "SOURCE:STEM N TIME" (TIME when it
// was made; kept KEEP_S, not refreshed by use), so every later file of that capture, a late
// verdict included, goes beside it, across restarts and across the catch-up's passes
// (tools/store_catchup.py keeps the same file). Every writer holds an flock on DIR itself
// for its read, choice and write, and writes through a tmp name of its own.
struct DupMap {
    static constexpr double KEEP_S = 48 * 3600;
    struct Entry {
        int n;
        double t;
    };
    // N for (source, stem) in dir, made at the capture's first file and kept. files: a
    // capture's audio or sidecar there holds its N too (false for a verdict, which joins the
    // station's own capture there: that capture has no entry when the station wrote it
    // straight into the store).
    static int choose(const std::string& dir, const std::string& source, const std::string& stem, bool files = true) {
        Locked l(dir);
        auto m = read(dir);
        const std::string key = source + ":" + stem;
        auto it = m.find(key);
        if (it != m.end()) return it->second.n;  // a use does not refresh it
        // Who holds STEM.dupK (K 0: the plain stem): another source's entry, or a capture's
        // audio or sidecar there.
        auto owned = [&](int k) {
            for (auto& [kk, e] : m)
                if (kk != key && e.n == k && kk.substr(kk.find(':') + 1) == stem) return true;
            if (!files) return false;
            const std::string st = k ? stem + ".dup" + std::to_string(k) : stem;
            return file_exists(dir + "/" + st + ".wav") || file_exists(dir + "/" + st + ".json");
        };
        int n = 0;
        if (owned(0))
            for (n = 2; owned(n); ++n) {}
        m[key] = {n, unix_s()};
        write(dir, m);
        return n;
    }
    static void forget(const std::string& dir, const std::string& source, const std::string& stem) {
        Locked l(dir);
        auto m = read(dir);
        if (m.erase(source + ":" + stem)) write(dir, m);
    }

private:
    struct Locked {
        int fd;
        explicit Locked(const std::string& dir) {
            fd = ::open(dir.c_str(), O_RDONLY | O_DIRECTORY | O_CLOEXEC);  // the directory itself: no lock file
            if (fd >= 0) ::flock(fd, LOCK_EX);
        }
        ~Locked() {
            if (fd >= 0) ::close(fd);  // closing drops the lock
        }
    };
    static std::map<std::string, Entry> read(const std::string& dir) {
        std::map<std::string, Entry> m;
        if (FILE* f = std::fopen((dir + "/.dupmap").c_str(), "re")) {
            char s[320];
            int n;
            double t;
            char line[400];
            int bad = 0;
            while (std::fgets(line, sizeof line, f)) {  // "SOURCE:STEM N TIME"; any other line is skipped
                const char* c = std::strchr(line, ':');
                if (std::sscanf(line, "%319s %d %lf", s, &n, &t) == 3 && c && c < line + std::strlen(s) && c[1] != ' ')
                    m[s] = {n, t};
                else if (line[0] != '\n')
                    ++bad;
            }
            if (bad) std::fprintf(stderr, "ale-scan: results: %s/.dupmap: %d bad entries skipped\n", dir.c_str(), bad);
            std::fclose(f);
        }
        return m;
    }
    static void write(const std::string& dir, std::map<std::string, Entry>& m) {
        const double now = unix_s();
        for (auto it = m.begin(); it != m.end();) it = now - it->second.t > KEEP_S ? m.erase(it) : std::next(it);
        if (m.empty()) {  // nothing to keep: no file (an engine keeps nothing of record)
            ::unlink((dir + "/.dupmap").c_str());
            return;
        }
        char tag[64];
        std::snprintf(tag, sizeof tag, ".%d.%zu", static_cast<int>(::getpid()),
                      std::hash<std::thread::id>{}(std::this_thread::get_id()));
        const std::string tmp = dir + "/.dupmap.tmp" + tag;
        if (FILE* f = std::fopen(tmp.c_str(), "we")) {
            for (auto& [s, e] : m) std::fprintf(f, "%s %d %.0f\n", s.c_str(), e.n, e.t);
            std::fflush(f);
            fsync_fd(::fileno(f));
            std::fclose(f);
            std::rename(tmp.c_str(), (dir + "/.dupmap").c_str());
        }
    }
};

// The station's side of FILE results: each file written as DIR/.NAME.part, checked against
// its size and sha256, synced, renamed to DIR/NAME and the directory synced; only then is
// it acknowledged. A name already there with other contents gets ".dup2" (".dup3", ...)
// before its last extension. When a write in DIR fails, the rest of the run writes to the fallback, as
// the store-loss rules have it, and the file is asked for again (ok 0). on_done(name, path)
// runs for each file kept. Thread-safe: every link's reader may call frame().
class FileSink {
public:
    // verdict_fallback: where verdict jobs' results (FILE_VERDICT, the station's own) go once
    // DIR fails, apart from the overflow engine's captures (default: fallback).
    FileSink(std::string dir, std::string fallback, std::function<void(const std::string&, const std::string&)> on_done,
             std::string verdict_fallback = "", std::string remote_dir = "")
        : dir_(std::move(dir)), fb_(std::move(fallback)), vfb_(verdict_fallback.empty() ? fb_ : std::move(verdict_fallback)),
          rdir_(remote_dir.empty() ? dir_ : std::move(remote_dir)), on_done_(std::move(on_done)) {}
    // A FILE frame; when it ends a file (or fails one), ack is set to the FILE_ACK payload.
    void frame(const std::vector<uint8_t>& payload, std::vector<uint8_t>& ack) {
        ack.clear();
        last_ = mono_s();
        FileMsg m;
        if (!parse_file(payload, m)) return;
        std::lock_guard<std::mutex> lk(m_);
        Part& p = parts_[m.name];
        if (m.offset == 0 || !p.f || p.at != m.offset) {
            if (p.f) std::fclose(p.f), ::unlink(p.tmp.c_str());
            p = Part{};
            if (m.offset != 0) return;  // the middle of a file we do not have: it comes again from 0
            // The overflow engine's captures (FILE_RESULT) may have a directory of their own
            // (remote_dir: on the station's fallback, apart from its own captures).
            p.dir = use_fb_ ? (m.kind == proto::FILE_VERDICT ? vfb_ : fb_) : (m.kind == proto::FILE_RESULT ? rdir_ : dir_);
            mkdirs(p.dir);
            p.tmp = p.dir + "/." + m.name + ".part";
            p.f = std::fopen(p.tmp.c_str(), "wbe");
            if (!p.f) return fail(m, ack, "cannot create");
        }
        if (m.n && std::fwrite(m.data, 1, m.n, p.f) != m.n) return fail(m, ack, "write failed");
        p.h.update(m.data, m.n);
        p.at += m.n;
        if (!m.last) return;
        const std::string sha = p.h.hex();
        if (std::fflush(p.f) != 0 || !fsync_fd(::fileno(p.f))) return fail(m, ack, "fsync failed");
        std::fclose(p.f);
        p.f = nullptr;
        if (p.at != m.total || sha != m.sha) {
            std::fprintf(stderr, "ale-scan: results: %s: size or sha256 does not match (asked for again)\n", m.name.c_str());
            ::unlink(p.tmp.c_str());
            parts_.erase(m.name);
            ack = file_ack(m.kind, m.name, false);
            return;
        }
        std::string dest = place(p.dir, m, sha);
        // Put in place without ever replacing a file there (a link fails on a name that
        // exists): a name taken since place() looked gets the next .dupK, the same file again
        // is kept once.
        {
            int k = 2;
            for (;;) {
                if (::link(p.tmp.c_str(), dest.c_str()) == 0) break;
                if (errno != EEXIST) return fail(m, ack, "link failed");
                if (Sha256::file_hex(dest) == sha) break;
                dest = p.dir + "/" + split_stem(m.name).first + ".dup" + std::to_string(k++) + split_stem(m.name).second;
            }
        }
        ::unlink(p.tmp.c_str());
        if (!fsync_dir(p.dir)) return fail(m, ack, "directory sync failed");
        ++kept_;
        const std::string dir = p.dir;
        parts_.erase(m.name);
        ack = file_ack(m.kind, m.name, true);
        if (on_done_) on_done_(m.name, dest);
    }
    uint64_t kept() const { return kept_.load(); }
    // Monotonic time of the last FILE frame (0: none yet).
    double last_frame() const { return last_.load(); }
    std::string here() const { return use_fb_ ? fb_ : dir_; }

private:
    struct Part {
        FILE* f = nullptr;
        std::string tmp, dir;
        uint64_t at = 0;
        Sha256 h;
    };
    // Where a file goes. A verdict job's files (FILE_VERDICT) go beside the station's own
    // capture of that stem. A capture of the engine's own (FILE_RESULT) whose stem the
    // directory already has (the station's capture of the same second and channel) goes in
    // as STEM.dupN.*, N the first with no file of that stem; the choice is kept on disk in
    // DIR/.dupmap ("STEM N", N 0 for no clash) from its first file to its STEM.done, so all
    // its files pair, across restarts too.
    // Where a file goes (DupMap): an overflow engine's own capture (FILE_RESULT) is
    // "remote"; a verdict job's results (FILE_VERDICT) go with the station's own capture of
    // that stem, wherever the catch-up put it; a verdict job's own files (FILE_JOB, on the
    // overflow engine) are "job", their choice ended at their WAV.
    std::string place(const std::string& dir, const FileMsg& m, const std::string&) {
        auto [stem, rest] = split_stem(m.name);
        int n = 0;
        if (m.kind == proto::FILE_RESULT) {
            n = DupMap::choose(dir, "remote", stem);
        } else if (m.kind == proto::FILE_VERDICT) {
            n = DupMap::choose(dir, "station", stem, false);
        } else if (m.kind == proto::FILE_JOB) {
            n = DupMap::choose(dir, "job", stem);
            if (rest == ".wav") DupMap::forget(dir, "job", stem);  // a job's last file
        }
        return dir + "/" + (n ? stem + ".dup" + std::to_string(n) + rest : m.name);
    }
    void fail(const FileMsg& m, std::vector<uint8_t>& ack, const char* what) {
        Part& p = parts_[m.name];
        if (p.f) std::fclose(p.f);
        ::unlink(p.tmp.c_str());
        parts_.erase(m.name);
        if (!use_fb_ && !fb_.empty()) {
            use_fb_ = true;
            std::fprintf(stderr, "ale-scan: results: %s in %s (%s); results go to %s from now on\n", what,
                         dir_.c_str(), std::strerror(errno), fb_.c_str());
        } else {
            std::fprintf(stderr, "ale-scan: results: %s: %s (%s)\n", m.name.c_str(), what, std::strerror(errno));
        }
        ack = file_ack(m.kind, m.name, false);
    }
    std::string dir_, fb_, vfb_, rdir_;
    std::atomic<bool> use_fb_{false};
    std::function<void(const std::string&, const std::string&)> on_done_;
    std::mutex m_;
    std::map<std::string, Part> parts_;
    std::atomic<uint64_t> kept_{0};
    std::atomic<double> last_{0};
};

// ---- one connection to an engine -------------------------------------------------------

class Link {
public:
    struct Hooks {
        std::function<void(const std::string&)> word;                     // a WORD's JSON
        std::function<void(const std::vector<uint8_t>&, Link&)> file;     // a FILE frame
        std::function<void(uint8_t, const std::string&, bool)> file_ack;  // a FILE_ACK
    };
    Link() = default;
    ~Link() { close(); }
    Link(const Link&) = delete;
    Link& operator=(const Link&) = delete;

    // Connect, HELLO (front-end features FEAT_FILES) and wait for the probe's ACK.
    // fe_features: what this front end takes; FEAT_FILES only on the station's long-lived
    // link, so results are not sent on a link that will close (a drain, a verdict job).
    bool open(const std::string& addr, const std::vector<double>& offsets, unsigned max_fec, Hooks hooks,
              std::string& err, uint32_t fe_features = 0) {
        close();
        int fd = proto::connect_tcp(addr, err);
        if (fd < 0) return false;
        proto::Out h;
        h.put<uint32_t>(proto::VERSION);
        h.put<uint32_t>(max_fec);
        h.put<uint32_t>(static_cast<uint32_t>(offsets.size()));
        for (double d : offsets) h.put<double>(d);
        h.put<uint32_t>(fe_features);
        proto::Out e;
        e.put<uint32_t>(0);
        timeval tv{5, 0};
        setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof tv);
        uint32_t type = 0;
        std::vector<uint8_t> payload;
        if (!proto::send_frame(fd, proto::HELLO, h.b) || !proto::send_frame(fd, proto::END, e.b)) {
            err = "hello failed";
        } else {
            // The probe's ACK; results may already be coming (FILE frames): skipped, they come again.
            for (;;) {
                if (!proto::recv_frame(fd, type, payload)) { err = "no answer (link up, engine not there)"; break; }
                if (type != proto::ACK) continue;
                proto::In in{payload.data(), payload.size()};
                in.get<uint32_t>();
                in.get<uint64_t>();
                in.get<int64_t>();
                features_ = in.ok && in.left >= 4 ? in.get<uint32_t>() : 0;
                tv = {0, 0};
                setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof tv);
                fd_ = fd;
                dead_ = false;
                hooks_ = std::move(hooks);
                addr_ = addr;
                reader_ = std::thread([this] { read_loop(); });
                return true;
            }
        }
        ::close(fd);
        return false;
    }
    bool up() const { return fd_ >= 0 && !dead_; }
    uint32_t features() const { return features_; }
    const std::string& addr() const { return addr_; }
    void close() {
        if (fd_ >= 0) ::shutdown(fd_, SHUT_RDWR);
        if (reader_.joinable()) reader_.join();
        if (fd_ >= 0) ::close(fd_);
        fd_ = -1;
        dead_ = true;
    }
    // One frame, whole within timeout_s, or the link is broken.
    bool send(uint32_t type, const std::vector<uint8_t>& b, double timeout_s = 10) {
        std::lock_guard<std::mutex> lk(send_m_);
        if (!up()) return false;
        const uint32_t h[3] = {proto::MAGIC, type, static_cast<uint32_t>(b.size())};
        const auto by = std::chrono::steady_clock::now() + std::chrono::milliseconds(static_cast<int>(timeout_s * 1000));
        if (!send_by(reinterpret_cast<const char*>(h), sizeof h, by)
            || (!b.empty() && !send_by(reinterpret_cast<const char*>(b.data()), b.size(), by))) {
            dead_ = true;
            cv_.notify_all();
            return false;
        }
        return true;
    }
    // Wait until visit id is acknowledged to samples (UINT64_MAX: finished), the link
    // breaks, or timeout_s passes. Returns what is acknowledged.
    uint64_t wait_acked(uint32_t id, uint64_t samples, double timeout_s) {
        std::unique_lock<std::mutex> lk(m_);
        cv_.wait_for(lk, std::chrono::duration<double>(timeout_s),
                     [&] { return dead_.load() || (ack_id_ == id && acked_ >= samples); });
        return ack_id_ == id ? acked_ : 0;
    }

private:
    bool send_by(const char* c, size_t n, std::chrono::steady_clock::time_point by) {
        while (n) {
            ssize_t w = ::send(fd_, c, n, MSG_NOSIGNAL | MSG_DONTWAIT);
            if (w > 0) {
                c += w;
                n -= static_cast<size_t>(w);
                continue;
            }
            if (w < 0 && errno != EAGAIN && errno != EWOULDBLOCK && errno != EINTR) return false;
            const auto left = std::chrono::duration_cast<std::chrono::milliseconds>(by - std::chrono::steady_clock::now());
            if (left.count() <= 0) return false;
            pollfd p{fd_, POLLOUT, 0};
            if (::poll(&p, 1, static_cast<int>(left.count())) < 0 && errno != EINTR) return false;
        }
        return true;
    }
    void read_loop() {
        std::vector<uint8_t> payload;
        uint32_t type;
        while (proto::recv_frame(fd_, type, payload)) {
            if (type == proto::WORD) {
                if (hooks_.word) hooks_.word(std::string(payload.begin(), payload.end()));
            } else if (type == proto::ACK) {
                proto::In in{payload.data(), payload.size()};
                uint32_t id = in.get<uint32_t>();
                uint64_t done = in.get<uint64_t>();
                std::lock_guard<std::mutex> lk(m_);
                if (done == proto::ACK_REFUSED) {  // the engine refuses this visit's frames
                    refused_ = true;
                    cv_.notify_all();
                    continue;
                }
                ack_id_ = id;
                acked_ = done;
                cv_.notify_all();
            } else if (type == proto::FILE) {
                if (hooks_.file) hooks_.file(payload, *this);
            } else if (type == proto::FILE_ACK) {
                uint8_t kind;
                std::string name;
                bool ok;
                if (hooks_.file_ack && parse_file_ack(payload, kind, name, ok)) hooks_.file_ack(kind, name, ok);
            }
        }
        std::lock_guard<std::mutex> lk(m_);
        dead_ = true;
        cv_.notify_all();
    }
    int fd_ = -1;
    std::atomic<bool> dead_{true};
    uint32_t features_ = 0;
    std::string addr_;
    Hooks hooks_;
    std::thread reader_;
    std::mutex send_m_, m_;
    std::condition_variable cv_;
    uint32_t ack_id_ = 0;
    uint64_t acked_ = 0;
    std::atomic<bool> refused_{false};

public:
    // The engine refused this link's visit (ACK_REFUSED).
    bool refused() const { return refused_.load(); }
};

// ---- the drainer -----------------------------------------------------------------------
//
// One spooled job at a time, oldest first, over a connection of its own to the engine that
// target() names ("" while none can take it). Frames go no more than LEAD_S of audio ahead
// of the engine's acknowledgements. A job is deleted once its END is acknowledged (every
// word sent and printed). A link that breaks mid-job sends the job again from its start
// later; its words already printed (JOB.words) are not printed again.
class Drainer {
public:
    static constexpr double LEAD_S = 20;
    struct Config {
        std::vector<std::string> dirs;  // spool and fallback
        std::vector<double> offsets;
        unsigned max_fec = 3;
        std::function<std::string()> target;                       // address, or "" (wait)
        std::function<bool(const std::string&)> print;             // a word: printed (true) or a repeat (false)
        std::function<void(const std::vector<uint8_t>&, Link&)> file;  // FILE results on this link
        double stall_s = 120;  // no ACK progress this long, mid-job or on its END: that try fails
        double retry_s = 30;   // a job whose try failed waits this long; the next job goes first
    };
    // A job is set aside in bad/ when engines refuse it outright (ACK_REFUSED) MAX_REFUSALS
    // times, or when it fails on two different engines. A link that drops, or an engine that
    // stalls, is the link's or the engine's doing: the job waits retry_s and is sent again.
    static constexpr int MAX_REFUSALS = 2;
    explicit Drainer(Config c) : c_(std::move(c)) { th_ = std::thread([this] { run(); }); }
    // As SpoolWriter: destroy only after stopped_within() said yes (a read of a hung store).
    ~Drainer() {
        request_stop();
        if (th_.joinable()) th_.join();
    }
    void request_stop() {
        stop_ = true;
        cv_.notify_all();
    }
    bool stopped_within(double timeout_s) {
        const double until = mono_s() + timeout_s;
        while (!ended_.load() && mono_s() < until) std::this_thread::sleep_for(std::chrono::milliseconds(50));
        return ended_.load();
    }
    // Jobs waiting (closed, not yet finished), and the audio in them, seconds.
    size_t waiting() const { return waiting_.load(); }
    bool busy() const { return busy_.load(); }
    void wake() { cv_.notify_all(); }
    // Wait until nothing is waiting, at most timeout_s.
    bool idle_within(double timeout_s) {
        const double until = mono_s() + timeout_s;
        while (mono_s() < until) {
            if (waiting_.load() == 0 && !busy_.load()) return true;
            std::this_thread::sleep_for(std::chrono::milliseconds(100));
        }
        return waiting_.load() == 0 && !busy_.load();
    }

private:
    void run() {
        run_loop();
        ended_ = true;
    }
    void run_loop() {
        while (!stop_) {
            auto jobs = list_jobs(c_.dirs);
            waiting_ = jobs.size();
            // The oldest job not waiting after a failed try: one wedged job does not hold the rest.
            const SpoolJob* next = nullptr;
            const double now = mono_s();
            for (auto& j : jobs) {
                auto w = not_before_.find(j.name);
                if (w == not_before_.end() || w->second <= now) { next = &j; break; }
            }
            std::string addr = next ? c_.target() : std::string();
            if (!next || addr.empty()) {
                std::unique_lock<std::mutex> lk(m_);
                cv_.wait_for(lk, std::chrono::seconds(1));
                continue;
            }
            busy_ = true;
            drain(*next, addr);
            busy_ = false;
        }
    }
    void drain(const SpoolJob& j, const std::string& addr) {
        // The words this job printed before (an earlier try).
        // Printed before: by an earlier try, or live by ale-scan's decoders (in any directory).
        std::set<std::pair<long long, long long>> printed;
        for (auto& wpath : j.all_words)
            if (FILE* f = std::fopen(wpath.c_str(), "re")) {
                double k, u;
                while (std::fscanf(f, "%lf %lf", &k, &u) == 2) printed.insert({std::llround(k * 1000), std::llround(u * 1000)});
                std::fclose(f);
            }
        FILE* wf = std::fopen(j.words.c_str(), "ae");
        std::mutex wm;
        Link link;
        Link::Hooks hk;
        hk.word = [&](const std::string& js) {
            double khz, u;
            if (!WordLedger::fields(js, khz, u)) return;
            if (u < cut_lo_.load()) return;  // the lead-in: printed by the engine it was cut from
            std::lock_guard<std::mutex> lk(wm);
            for (auto& p : printed)
                if (p.first == std::llround(khz * 1000) && std::fabs(p.second / 1000.0 - u) < WordLedger::SLOT_S) return;
            if (c_.print(js) && wf) {
                std::fprintf(wf, "%.3f %.3f\n", khz, u);
                std::fflush(wf);
                fsync_fd(::fileno(wf));
            }
        };
        hk.file = c_.file;
        cut_lo_ = -1e18;
        std::string err;
        if (!link.open(addr, c_.offsets, c_.max_fec, hk, err)) {
            if (wf) std::fclose(wf);
            if (addr != said_addr_ || err != said_err_)
                std::fprintf(stderr, "ale-scan: spool: engine %s: %s; job %s waits\n", addr.c_str(), err.c_str(), j.name.c_str());
            said_addr_ = addr;
            said_err_ = err;
            std::unique_lock<std::mutex> lk(m_);
            cv_.wait_for(lk, std::chrono::seconds(5));
            return;
        }
        said_addr_.clear();
        const double t0 = mono_s();
        std::fprintf(stderr, "ale-scan: spool: job %s to engine %s\n", j.name.c_str(), addr.c_str());
        uint32_t id = 0;
        uint64_t sent = 0;
        bool ended = false, ok = true;
        uint64_t seen = 0;  // ACK progress, for the stall bound
        double moved = mono_s();
        auto progressed = [&] {
            const uint64_t a = link.wait_acked(id, 0, 0);
            if (a != seen) { seen = a; moved = mono_s(); }
            return mono_s() - moved < c_.stall_s;
        };
        bool all_read = true;
        read_job(j, [&](uint32_t type, std::vector<uint8_t>& p) {
            if (!ok || stop_) return;
            if (type == SPOOL_CUT && p.size() >= 8) {
                double c;
                std::memcpy(&c, p.data(), 8);
                cut_lo_ = c;
                return;
            }
            if (type == proto::VISIT && p.size() >= 4) {
                std::memcpy(&id, p.data(), 4);
                sent = 0;
            } else if (type == proto::AUDIO && p.size() >= 8) {
                uint32_t n;
                std::memcpy(&n, p.data() + 4, 4);
                // No more than LEAD_S of audio ahead of the engine.
                while (ok && sent > link.wait_acked(id, 0, 0) + static_cast<uint64_t>(LEAD_S * AUDIO_RATE_)) {
                    link.wait_acked(id, sent - static_cast<uint64_t>(LEAD_S * AUDIO_RATE_), 1.0);
                    ok = link.up() && !stop_ && !link.refused() && progressed();
                }
                sent += n;
            } else if (type == proto::LOSS && p.size() >= 9) {
                uint32_t n;
                std::memcpy(&n, p.data() + 4, 4);
                if (p[8] == proto::LOSS_SKIPPED) sent += n;
            } else if (type == proto::END) {
                ended = true;
            } else if (type == proto::RECORD || type == proto::STATUS) {
            } else {
                return;
            }
            if (ok && (type != proto::LOSS || (link.features() & proto::FEAT_LOSS))) ok = link.send(type, p);
        }, &all_read);
        if (!id) {
            link.close();
            if (wf) std::fclose(wf);
            if (stop_) return;  // stopping: the job was not read, so nothing is known of it
            if (!all_read) {    // cannot be read now: left, tried again later
                std::fprintf(stderr, "ale-scan: spool: job %s cannot be read; tried again later\n", j.name.c_str());
                not_before_[j.name] = mono_s() + c_.retry_s;
                return;
            }
            set_aside(j, "it holds no visit");  // read whole: nothing to decode, never waited on
            return;
        }
        if (ok && !ended) {  // a job a crash cut short: its end, here
            proto::Out e;
            e.put<uint32_t>(id);
            ok = link.send(proto::END, e.b);
        }
        // Finished when the engine acknowledges the END: every word sent. Nothing acknowledged
        // for END_ACK_S is a failed try.
        bool done = false;
        while (ok && !stop_) {
            const uint64_t a = link.wait_acked(id, UINT64_MAX, 1.0);
            if (a == UINT64_MAX) { done = true; break; }
            ok = link.up() && !link.refused() && progressed();
        }
        link.close();
        if (wf) std::fclose(wf);
        if (done && !stop_) {
            remove_job(j);
            refusals_.erase(j.name);
            failed_on_.erase(j.name);
            not_before_.erase(j.name);
            std::fprintf(stderr, "ale-scan: spool: job %s done on engine %s in %.1f s\n", j.name.c_str(), addr.c_str(),
                         mono_s() - t0);
        } else if (!stop_) {
            // Set aside only on refusals, or on failing with two different engines; a dropped
            // or stalled link is retried after retry_s, after the other jobs.
            const bool refused = link.refused();
            if (refused) ++refusals_[j.name];
            if (link.wait_acked(id, 0, 0) == 0 || refused) failed_on_[j.name].insert(addr);
            if (refusals_[j.name] >= MAX_REFUSALS || failed_on_[j.name].size() >= 2) {
                set_aside(j, refusals_[j.name] >= MAX_REFUSALS ? "refused by the engine"
                                                               : "failed on two different engines");
                refusals_.erase(j.name);
                failed_on_.erase(j.name);
                not_before_.erase(j.name);
                return;
            }
            not_before_[j.name] = mono_s() + c_.retry_s;
            std::fprintf(stderr, "ale-scan: spool: job %s: not finished on %s (%s); sent again in %.0f s, after the "
                                 "other jobs\n", j.name.c_str(), addr.c_str(),
                         refused ? "refused" : !link.up() ? "link lost" : "no progress", c_.retry_s);
        }
    }
    static constexpr uint64_t AUDIO_RATE_ = 8000;
    Config c_;
    std::map<std::string, int> refusals_;
    std::map<std::string, std::set<std::string>> failed_on_;  // job -> engines it failed on, before any ACK
    std::map<std::string, double> not_before_;
    std::atomic<bool> stop_{false}, busy_{false}, ended_{false};
    std::atomic<double> cut_lo_{-1e18};
    std::atomic<size_t> waiting_{0};
    std::mutex m_;
    std::condition_variable cv_;
    std::string said_addr_, said_err_;
    std::thread th_;
};

// ---- verdicts handed to the overflow engine ---------------------------------------------
//
// The station's engine, behind on its capture hook, leaves STEM.offload beside a closed
// capture (ale-engine --offload-after). The shipper claims one by renaming it to
// STEM.offload.sent (the engine claims by renaming to STEM.offload.local: one rename wins),
// sends STEM.wav and STEM.json as verdict jobs, and the overflow engine returns the verdict
// files and STEM.done; done() then removes the claim. A claim with no answer within
// STALE_S, while the overflow engine is not there, goes back to STEM.offload for the
// station's engine.
class VerdictShipper {
public:
    static constexpr double STALE_S = 3600;
    struct Config {
        std::string dir;  // the station's captures (where its engine writes)
        std::vector<double> offsets;
        unsigned max_fec = 3;
        std::function<std::string()> target;  // the overflow engine's address, or ""
        std::function<void(const std::vector<uint8_t>&, Link&)> file;
    };
    explicit VerdictShipper(Config c) : c_(std::move(c)) {
        th_ = std::thread([this] {
            run();
            ended_ = true;
        });
    }
    ~VerdictShipper() {
        request_stop();
        if (th_.joinable()) th_.join();
    }
    void request_stop() {
        stop_ = true;
        cv_.notify_all();
    }
    bool stopped_within(double timeout_s) {
        const double until = mono_s() + timeout_s;
        while (!ended_.load() && mono_s() < until) std::this_thread::sleep_for(std::chrono::milliseconds(50));
        return ended_.load();
    }
    // Verdict jobs handed over and not yet answered.
    size_t pending() const {
        size_t n = 0;
        for (auto& f : list_dir(c_.dir)) n += ends_with(f, ".offload.sent");
        return n;
    }
    // Ship now rather than at the next 10 s tick.
    void wake() { cv_.notify_all(); }
    // A result named STEM.done came back: the verdict job STEM is finished.
    void done(const std::string& name) {
        if (!ends_with(name, ".done")) return;
        const std::string stem = name.substr(0, name.size() - 5);
        const std::string claim = c_.dir + "/" + stem + ".offload.sent";
        if (::unlink(claim.c_str()) == 0) {
            const std::string done = c_.dir + "/" + name;
            ::unlink(done.c_str());
            std::fprintf(stderr, "ale-scan: verdicts: %s came back from the overflow engine\n", stem.c_str());
        }
    }

private:
    void run() {
        while (!stop_) {
            {
                std::unique_lock<std::mutex> lk(m_);
                cv_.wait_for(lk, std::chrono::seconds(10));
            }
            if (stop_) return;
            const std::string addr = c_.target();
            auto names = list_dir(c_.dir);
            if (addr.empty()) {  // stale claims go back to the station's engine
                for (auto& n : names)
                    if (ends_with(n, ".offload.sent")) {
                        const std::string p = c_.dir + "/" + n;
                        if (unix_s() - file_mtime(p) > STALE_S)
                            std::rename(p.c_str(), p.substr(0, p.size() - 5).c_str());
                    }
                continue;
            }
            std::vector<std::string> todo;
            for (auto& n : names)
                if (ends_with(n, ".offload")) todo.push_back(n.substr(0, n.size() - 8));
            if (todo.empty()) continue;
            // An engine that refused a job (it runs no verdicts) is not asked again for a while:
            // the jobs stay with the station's engine, which takes them back when it is idle.
            if (addr == refused_by_ && mono_s() < refused_until_) continue;
            Link link;
            Link::Hooks hk;
            hk.file = c_.file;
            std::mutex am;
            std::condition_variable acv;
            std::map<std::string, int> acks;  // 1 ok, -1 refused
            hk.file_ack = [&](uint8_t, const std::string& name, bool ok) {
                std::lock_guard<std::mutex> lk(am);
                acks[name] = ok ? 1 : -1;
                acv.notify_all();
            };
            std::string err;
            if (!link.open(addr, c_.offsets, c_.max_fec, hk, err) || !(link.features() & proto::FEAT_FILES)) continue;
            for (auto& stem : todo) {
                const std::string mark = c_.dir + "/" + stem + ".offload";
                if (std::rename(mark.c_str(), (mark + ".sent").c_str()) != 0) continue;  // the engine took it
                ::utimensat(AT_FDCWD, (mark + ".sent").c_str(), nullptr, 0);
                bool ok = true;
                for (const char* ext : {".json", ".wav"}) {
                    const std::string name = stem + ext;
                    ok = ok && send_file(proto::FILE_JOB, c_.dir + "/" + name, name,
                                         [&](uint32_t t, const std::vector<uint8_t>& b) { return link.send(t, b); });
                    std::unique_lock<std::mutex> lk(am);
                    ok = ok && acv.wait_for(lk, std::chrono::seconds(60), [&] { return acks.count(name) || !link.up(); })
                         && acks[name] == 1;
                }
                if (!ok) {
                    std::rename((mark + ".sent").c_str(), mark.c_str());
                    std::lock_guard<std::mutex> lk(am);
                    bool refused = false;
                    for (const char* ext : {".json", ".wav"}) {
                        auto it = acks.find(stem + ext);
                        refused = refused || (it != acks.end() && it->second == -1);
                    }
                    if (refused) {
                        refused_by_ = addr;
                        refused_until_ = mono_s() + REFUSED_S;
                        std::fprintf(stderr, "ale-scan: verdicts: the overflow engine %s refused %s; the station keeps it\n",
                                     addr.c_str(), stem.c_str());
                    }
                    break;
                }
                std::fprintf(stderr, "ale-scan: verdicts: %s handed to the overflow engine %s\n", stem.c_str(), addr.c_str());
            }
            // Results come back on any link; this one stays a moment for them.
            for (int i = 0; i < 20 && link.up() && !stop_; ++i) std::this_thread::sleep_for(std::chrono::milliseconds(100));
        }
    }
    static constexpr double REFUSED_S = 600;
    Config c_;
    std::string refused_by_;
    double refused_until_ = 0;
    std::atomic<bool> stop_{false}, ended_{false};
    std::mutex m_;
    std::condition_variable cv_;
    std::thread th_;
};

}  // namespace route
}  // namespace gale
