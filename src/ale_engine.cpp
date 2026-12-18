// SPDX-License-Identifier: GPL-3.0-or-later
//
// ale-engine — the decode back end for ale-scan.
//
// Listens for one ale-scan front end at a time (engine_proto.h). The front end runs
// the radio and cuts out channels; it sends each window visit's channels as 8 kHz
// audio. ale-engine runs the ALE receivers (the CPU-heavy part), prints every
// decoded word as a JSON line on stdout, sends it back to the front end, and acks
// each audio block with the last sign of ALE traffic so the front end knows when
// to hold a window.
//
//   ale-engine --listen 127.0.0.1:7373 [--threads N] >> words.jsonl
//
// SIGTERM, SIGINT or SIGHUP (a stop or redeploy) ends the connection in hand as if the
// front end had hung up: the visit is finished, every open capture is closed (its WAV
// header and JSON sidecar written), and the engine exits 0.
//
// A visit whose link is lost while a capture is open (a net held for an hour, through an
// engine that fell behind) keeps its captures open for PARK_S: when the front end brings
// the visit back (VISIT with resume), they go on, sample-exact, with the audio the engine
// missed sent as backfill. Anything else that arrives first closes them.
//
// --on-capture CMD runs CMD CAPTURE.wav as each capture closes (after its sidecar is
// written, which carries the channel's ALE offset), one at a time in close order, beside
// the decoding: the modem verdicts (tools/modem_verdict.py). A capture closed while the
// engine stops is left for `modem_verdict.py --pending DIR`. The queue holds every capture
// (names only): none is dropped.
//
// Decode routing (docs/decode-routing.md). More than one front end may be connected at a
// time (the station's live link, its spool drainer, its verdict shipper); each connection
// has a thread, and the decoders take turns on one pool.
//   --tag NAME            the "engine" field of the words printed here (default "remote"):
//                         "station" on the station's own engine
//   --captures-fallback DIR  where captures go once --captures stops taking writes
//   --offload-after S     with the hook behind by more than S s of capture audio, a closed
//                         capture gets CAPTURE.offload instead (the station's front end
//                         ships it to the overflow engine); the engine takes such captures
//                         back when its queue is empty
//   --return-files        results go back to the front end (FILE frames, FEAT_FILES): each
//                         closed capture, its sidecar, verdict and payloads, then STEM.done.
//                         Each file is deleted here once the front end has it (FILE_ACK).
//                         Verdict jobs (FILE frames from the front end) are run by the hook,
//                         and only their new files go back. For a big brain that keeps no
//                         audio.

#include "Codec/ale_decoder.h"
#include "data_capture.h"
#include "decode_route.h"
#include "engine_proto.h"
#include "pool.h"
#include "scan_common.h"

#include <atomic>
#include <cctype>
#include <cerrno>
#include <chrono>
#include <csignal>
#include <condition_variable>
#include <deque>
#include <fstream>
#include <algorithm>
#include <map>
#include <set>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <memory>
#include <mutex>
#include <pthread.h>
#include <fcntl.h>
#include <poll.h>
#include <cmath>
#include <spawn.h>
#include <sstream>
#include <sys/wait.h>
#include <string>
#include <thread>
#include <vector>

extern char** environ;

using namespace gale;

namespace {

void usage() {
    std::fprintf(stderr,
        "usage: ale-engine --listen HOST:PORT [--threads N]\n"
        "  --listen HOST:PORT  where ale-scan connects (e.g. 127.0.0.1:7373 behind an ssh tunnel)\n"
        "  --threads N         decoder threads (default: all cores)\n"
        "  --soft              soft decisions (as ale-rx --soft): tone-power likelihoods, soft\n"
        "                      (Chase) Golay and the soft quality gate\n"
        "  --max-fec N         drop words needing more than N Golay corrections, 0..24, in place\n"
        "                      of the front end's --max-fec (default: the front end's)\n"
        "  --status FILE       write engine and front-end state here every 10 s (JSON)\n"
        "  --captures DIR      record data transmissions (110A and the like) as WAV + JSON here\n"
        "  --on-capture CMD    run CMD CAPTURE.wav as each capture closes, one at a time (words split\n"
        "                      on spaces; e.g. \"nice -n 10 python3 -I tools/modem_verdict.py\")\n"
        "  --on-capture-timeout S  kill a hook run after S seconds (default 300)\n"
        "  --pace F            test: decode no faster than F x real time, standing in for a loaded\n"
        "                      host (0.5: the engine falls behind by half of every second sent)\n"
        "  --tag NAME          the words' \"engine\" field (default remote; the station's own: station)\n"
        "  --captures-fallback DIR  captures go here once --captures stops taking writes\n"
        "  --offload-after S   hook behind by more than S s of capture audio: mark closed captures\n"
        "                      CAPTURE.offload for the overflow engine instead\n"
        "  --service-plan S FILE  the channels of service S: FILE's chan lines naming S, and every\n"
        "                      dial of FILE when FILE is S's plan alone (docs/station-controller.md)\n"
        "  --service-captures S DIR  service S's captures go here, never to --captures (none are made\n"
        "                      for S without it)\n"
        "  --service-captures-fallback S DIR  S's captures once DIR stops taking writes\n"
        "  --local-only S      S's captures are never marked for the overflow engine\n"
        "  --return-files      send captures and verdicts back to the front end (FILE frames) and\n"
        "                      delete each here once it has it; run verdict jobs it sends\n"
        "Decoded words: JSON lines on stdout, and sent back to the front end.\n");
}

// What the engine and its front end are doing, written to --status for the health check.
struct Status {
    std::mutex m;
    bool connected = false;
    double connected_since = 0, last_frame = 0, last_word = 0;
    uint64_t visits = 0, words = 0, connects = 0;
    double audio_s = 0;          // channel-seconds of audio decoded
    std::string front_end = "{}";  // last STATUS JSON from the front end
    int conns = 0;                 // front ends connected now
    uint64_t returned = 0;         // files sent back and acknowledged (--return-files)
} status;

std::string tag = "remote";       // --tag
std::string capture_dir;          // --captures; empty: off
std::string capture_fb;           // --captures-fallback
std::atomic<bool> captures_failed{false};
std::string cap_dir_now() { return captures_failed.load() && !capture_fb.empty() ? capture_fb : capture_dir; }
std::mutex out_m;                 // stdout: the word log
void capture_io_error(const std::string& dir) {
    if (captures_failed.exchange(true)) return;
    std::fprintf(stderr, "ale-engine: captures: %s stopped taking writes; captures go to %s from now on\n", dir.c_str(),
                 capture_fb.empty() ? "(no --captures-fallback: nowhere)" : capture_fb.c_str());
}
// Captures by service (the station never forwards between networks). A channel in a
// --service-plan is that service's: its captures go to its --service-captures (and its
// fallback), never to --captures; with no directory of its own it is never captured. A
// --local-only service's captures are never marked for the overflow engine. A channel in no
// service plan goes to --captures as before. No service's name is in this code.
struct SvcCaptures {
    std::string dir, fb;
    bool local_only = false;
    std::atomic<bool> failed{false};
    std::string now() const { return failed.load() && !fb.empty() ? fb : dir; }
};
std::map<std::string, std::unique_ptr<SvcCaptures>> svc_caps;  // service -> its captures
std::map<long long, std::string> dial_service;                 // Hz -> service, from --service-plan
std::map<long long, std::string> dial_label;                   // Hz -> the chan line's label, from --service-plan
SvcCaptures& svc_entry(const std::string& sv) {
    auto& e = svc_caps[sv];
    if (!e) e = std::make_unique<SvcCaptures>();
    return *e;
}
// The (service, label) a capture's sidecar carries for this dial, from the service plans: the
// core takes received traffic's service from them, never from the dial (docs/station-controller.md,
// "Captures carry their channel"). Empty when the dial is in no service plan; label empty when
// its chan line names none, or one that is not a plain token (it is written into JSON as is).
std::pair<std::string, std::string> channel_of(double dial_hz) {
    const long long hz = std::llround(dial_hz);
    auto near = [hz](const std::map<long long, std::string>& m) -> std::string {
        auto it = m.lower_bound(hz - 1);
        return it == m.end() || it->first > hz + 1 ? std::string() : it->second;
    };
    std::string label = near(dial_label);
    for (char ch : label)
        if (!std::isalnum(static_cast<unsigned char>(ch)) && !std::strchr("_.+-/", ch)) { label.clear(); break; }
    return {near(dial_service), label};
}
// The service of the channel on this dial, or nullptr when it is in no service plan.
SvcCaptures* service_caps(double dial_hz) {
    if (dial_service.empty()) return nullptr;
    const long long hz = std::llround(dial_hz);
    auto it = dial_service.lower_bound(hz - 1);
    if (it == dial_service.end() || it->first > hz + 1) return nullptr;
    return &svc_entry(it->second);
}
void svc_capture_io_error(SvcCaptures* sc, const std::string& dir) {
    if (sc->failed.exchange(true)) return;
    std::fprintf(stderr, "ale-engine: a service's captures: %s stopped taking writes; they go to %s from now on\n",
                 dir.c_str(), sc->fb.empty() ? "(no --service-captures-fallback: nowhere)" : sc->fb.c_str());
}
bool under(const std::string& path, const std::string& dir) {
    return !dir.empty() && path.size() > dir.size() && path.compare(0, dir.size(), dir) == 0 && path[dir.size()] == '/';
}
// A service's channels from a plan: its chan lines naming sv, and every window dial when the
// plan names sv alone (a "service", "world" or "services" line with sv only) or no service.
bool load_service_plan(const std::string& sv, const std::string& path, std::string& err) {
    std::ifstream f(path);
    if (!f) { err = path + ": cannot open"; return false; }
    std::string line;
    std::vector<std::string> named;
    std::vector<long long> dials;
    size_t got = 0;
    while (std::getline(f, line)) {
        std::istringstream s(line);
        std::string k;
        if (!(s >> k) || k[0] == '#') continue;
        if (k == "service" || k == "world" || k == "services") {
            for (std::string x; s >> x;) named.push_back(x);
        } else if (k == "window") {
            double c, d;
            s >> c;
            while (s >> d) dials.push_back(std::llround(d));
        } else if (k == "chan") {
            double hz;
            std::string label, csv;
            if ((s >> hz >> label >> csv) && csv == sv) {
                dial_service[std::llround(hz)] = sv;
                if (label != "-") dial_label[std::llround(hz)] = label;
                ++got;
            }
        }
    }
    const bool alone = named.empty() || (named.size() == 1 && named[0] == sv);
    if (!alone && std::find(named.begin(), named.end(), sv) == named.end()) {
        err = path + ": not a plan of service " + sv;
        return false;
    }
    if (alone)
        for (long long d : dials) { dial_service.emplace(d, sv); ++got; }
    if (got == 0) { err = path + ": no channel of service " + sv; return false; }
    svc_entry(sv);
    return true;
}

std::string stem_of(const std::string& wav) {  // DIR/NAME.wav -> NAME
    std::string n = wav.substr(wav.rfind('/') + 1);
    return n.size() > 4 ? n.substr(0, n.size() - 4) : n;
}
std::string dir_of(const std::string& path) { return path.substr(0, path.rfind('/')); }

// Numbers the status file reports from parts declared further down.
double hook_backlog_s();
size_t hook_queued();
size_t outbox_waiting();

void write_status(const std::string& path) {
    std::string tmp = path + ".tmp";
    FILE* f = std::fopen(tmp.c_str(), "w");
    if (!f) return;
    {
        std::lock_guard<std::mutex> lk(status.m);
        std::fprintf(f, "{\"t\":%.3f,\"connected\":%s,\"connected_since\":%.3f,\"last_frame\":%.3f,"
                        "\"last_word\":%.3f,\"visits\":%llu,\"words\":%llu,\"connects\":%llu,"
                        "\"audio_channel_s\":%.1f,\"tag\":\"%s\",\"connections\":%d,\"captures_dir\":\"%s\","
                        "\"hook_queue\":%zu,\"hook_backlog_s\":%.1f,\"outbox_waiting\":%zu,\"returned\":%llu,"
                        "\"front_end\":%s}\n",
                     now_unix(), status.connected ? "true" : "false", status.connected_since, status.last_frame,
                     status.last_word, static_cast<unsigned long long>(status.visits),
                     static_cast<unsigned long long>(status.words), static_cast<unsigned long long>(status.connects),
                     status.audio_s, tag.c_str(), status.conns, cap_dir_now().c_str(), hook_queued(), hook_backlog_s(),
                     outbox_waiting(), static_cast<unsigned long long>(status.returned), status.front_end.c_str());
    }
    std::fclose(f);
    std::rename(tmp.c_str(), path.c_str());
}

struct Visit {
    uint32_t id = 0;
    uint32_t window = 0;
    std::vector<WordPlace> places;
    std::vector<std::unique_ptr<AleReceiver>> rx;
    std::vector<std::unique_ptr<DataCapture>> cap;  // data (110A) capture per channel
    ClockFix clk;
    // The visit's audio index: where this connection's audio starts (base, > 0 for a
    // visit that came back after a link loss), of the next sample (pos), and where the
    // decoders start (rx_at: after any backfill; UINT64_MAX until then).
    uint64_t base = 0, pos = 0, rx_at = UINT64_MAX;
    std::vector<double> t_idx0;  // per channel: host UTC of audio index 0 of the visit
};

// Captures of a visit whose link was lost, waiting for it to come back (on any
// connection: a front end that reconnects gets a new one). Closed after PARK_S, or when the
// engine stops.
struct Parked {
    uint32_t id = 0, window = 0;
    double t_idx0 = 0;
    std::vector<std::unique_ptr<DataCapture>> cap;
    std::chrono::steady_clock::time_point at;
};
constexpr double PARK_S = 600;
std::mutex park_m;
std::deque<Parked> parked;

void unpark_old(bool all, const char* why) {
    std::deque<Parked> gone;
    {
        std::lock_guard<std::mutex> lk(park_m);
        for (auto it = parked.begin(); it != parked.end();) {
            if (all || std::chrono::steady_clock::now() - it->at > std::chrono::duration<double>(PARK_S)) {
                gone.push_back(std::move(*it));
                it = parked.erase(it);
            } else {
                ++it;
            }
        }
    }
    for (auto& p : gone) std::fprintf(stderr, "ale-engine: visit %u: kept captures closed (%s)\n", p.id, why);
    // gone's captures close here (headers and sidecars written), outside the lock
}

constexpr uint32_t FEATURES = proto::FEAT_LOSS | proto::FEAT_RESUME | proto::FEAT_FILES;

int max_fec_arg = -1;     // --max-fec; -1: the front end's (HELLO)
double pace = 0;          // --pace; 0: as fast as it goes
double offload_after = 0; // --offload-after; 0: off
bool return_files = false;  // --return-files

// A connection's socket and its write lock, shared with the outbox (which sends FILE
// frames on it) for as long as either holds it.
struct Conn {
    int fd = -1;
    std::mutex wmtx;
    uint32_t fe_features = 0;  // from HELLO
    std::atomic<bool> alive{true};
    std::atomic<bool> probed{false};  // the front end has its probe's ACK: files may follow it
    uint64_t serial = 0;
    bool send(uint32_t type, const std::vector<uint8_t>& b) {
        std::lock_guard<std::mutex> lk(wmtx);
        return alive.load() && proto::send_frame(fd, type, b);
    }
};
std::mutex conns_m;
std::map<uint64_t, std::shared_ptr<Conn>> conns;
std::condition_variable conns_cv;
uint64_t conn_serial = 0;

// The newest connection that takes FILE frames, or none.
std::shared_ptr<Conn> files_conn() {
    std::lock_guard<std::mutex> lk(conns_m);
    for (auto it = conns.rbegin(); it != conns.rend(); ++it)
        if (it->second->alive && it->second->probed && (it->second->fe_features & proto::FEAT_FILES)) return it->second;
    return nullptr;
}

// --on-capture: a queue of closed captures and one thread that runs the command on each.
// The child gets the default signal mask and dispositions (the engine blocks its stop
// signals in every thread), so a stop reaches it too. Its stdout goes to the engine's
// stderr: the engine's stdout is the word log. It runs in a process group of its own and
// is killed with it after --on-capture-timeout (default TIMEOUT_S). The queue holds every
// capture: none is dropped. With --offload-after, a capture closed while the queue is that
// far behind is marked CAPTURE.offload instead; with the queue empty, the hook takes such
// marked captures back (CAPTURE.offload.local while it runs them).
class CaptureHook {
public:
    static constexpr double TIMEOUT_S = 300;

    void start(const std::string& cmd, double timeout_s) {
        timeout_s_ = timeout_s > 0 ? timeout_s : TIMEOUT_S;
        std::istringstream s(cmd);
        for (std::string w; s >> w;) argv_.push_back(w);
        if (argv_.empty()) return;
        std::thread([this] { run(); }).detach();
    }
    bool on() const { return !argv_.empty(); }
    // A closed capture (or a verdict job's WAV).
    void add(const std::string& wav, bool job = false) {
        const double secs = static_cast<double>(route::file_size(wav)) / (2.0 * DataCapture::RATE);
        {
            std::lock_guard<std::mutex> lk(m_);
            bool local = false;
            for (auto& [sv, sc] : svc_caps)
                local = local || (sc->local_only && (under(wav, sc->dir) || under(wav, sc->fb)));
            if (!job && offload_after > 0 && backlog_s_ > offload_after && !local) {
                const std::string mark = wav.substr(0, wav.size() - 4) + ".offload";
                if (FILE* f = std::fopen(mark.c_str(), "we")) {
                    std::fclose(f);
                    std::fprintf(stderr, "ale-engine: hook %.0f s behind: %s marked for the overflow engine\n",
                                 backlog_s_, stem_of(wav).c_str());
                    return;
                }
            }
            q_.push_back({wav, secs});
            backlog_s_ += secs;
        }
        mark(wav, true);
        cv_.notify_one();
    }
    // .STEM.pending beside a capture, from its queueing to its verdict: the catch-up and the
    // outbox leave the capture where it is meanwhile, and a restart queues it again.
    static std::string marker(const std::string& wav) {
        const std::string d = dir_of(wav);
        return d + "/." + stem_of(wav) + ".pending";
    }
    static void mark(const std::string& wav, bool on) {
        if (!on) {
            ::unlink(marker(wav).c_str());
            return;
        }
        if (FILE* f = std::fopen(marker(wav).c_str(), "we")) std::fclose(f);
    }
    // At start: the captures (and verdict jobs) a stop left queued go back in the queue.
    void requeue_marked(const std::vector<std::pair<std::string, bool>>& dirs) {
        for (auto& [d, job] : dirs) {
            if (d.empty()) continue;
            for (auto& n : route::list_dir(d)) {
                if (n.size() < 10 || n[0] != '.' || !route::ends_with(n, ".pending")) continue;
                const std::string wav = d + "/" + n.substr(1, n.size() - 9) + ".wav";
                if (!route::file_exists(wav)) {
                    ::unlink((d + "/" + n).c_str());
                    continue;
                }
                std::fprintf(stderr, "ale-engine: hook: %s queued again (its verdict was pending at the last stop)\n",
                             n.substr(1, n.size() - 9).c_str());
                std::lock_guard<std::mutex> lk(m_);
                q_.push_back({wav, static_cast<double>(route::file_size(wav)) / (2.0 * DataCapture::RATE)});
            }
        }
        cv_.notify_one();
    }
    double backlog_s() {
        std::lock_guard<std::mutex> lk(m_);
        return backlog_s_;
    }
    size_t queued() {
        std::lock_guard<std::mutex> lk(m_);
        return q_.size() + (running_.empty() ? 0 : 1);
    }
    // Is this capture queued or running (its verdict not yet written)?
    bool holds(const std::string& stem) {
        std::lock_guard<std::mutex> lk(m_);
        if (stem_of(running_) == stem && !running_.empty()) return true;
        for (auto& j : q_)
            if (stem_of(j.wav) == stem) return true;
        return false;
    }
    void on_done(std::function<void(const std::string&)> f) { done_ = std::move(f); }

private:
    struct Job {
        std::string wav;
        double secs;
    };
    // With nothing queued: take back the captures marked for the overflow engine that it
    // has not claimed.
    void take_back() {
        if (offload_after <= 0) return;
        for (const std::string& d : {capture_dir, capture_fb}) {
            if (d.empty()) continue;
            for (auto& n : route::list_dir(d)) {
                if (!route::ends_with(n, ".offload")) continue;
                const std::string off = d + "/" + n, mine = off + ".local";
                if (std::rename(off.c_str(), mine.c_str()) != 0) continue;  // the shipper took it
                const std::string wav = d + "/" + n.substr(0, n.size() - 8) + ".wav";
                std::fprintf(stderr, "ale-engine: hook: %s taken back from the overflow engine's queue\n",
                             n.substr(0, n.size() - 8).c_str());
                mark(wav, true);
                std::lock_guard<std::mutex> lk(m_);
                const double secs = static_cast<double>(route::file_size(wav)) / (2.0 * DataCapture::RATE);
                q_.push_back({wav, secs});
                backlog_s_ += secs;
            }
        }
    }
    void run() {
        for (;;) {
            Job job;
            {
                std::unique_lock<std::mutex> lk(m_);
                if (q_.empty()) {
                    lk.unlock();
                    take_back();
                    lk.lock();
                }
                cv_.wait_for(lk, std::chrono::seconds(30), [this] { return !q_.empty(); });
                if (q_.empty()) continue;
                job = q_.front();
                q_.pop_front();
                running_ = job.wav;
            }
            run_one(job.wav);
            mark(job.wav, false);
            const std::string local = job.wav.substr(0, job.wav.size() - 4) + ".offload.local";
            ::unlink(local.c_str());
            {
                std::lock_guard<std::mutex> lk(m_);
                backlog_s_ = std::max(0.0, backlog_s_ - job.secs);
                running_.clear();
            }
            if (done_) done_(job.wav);
        }
    }
    // A verdict's outputs a run cut short left behind (partial payloads, a half verdict):
    // removed before the run, so what comes back is all from the one that finishes.
    static void clear_outputs(const std::string& wav) {
        const std::string d = dir_of(wav), stem = stem_of(wav);
        for (auto& n : route::list_dir(d)) {
            if (n[0] == '.' || route::split_stem(n).first != stem) continue;
            const std::string rest = route::split_stem(n).second;
            if (rest == ".wav" || rest == ".json" || rest == ".job" || rest == ".outbox" || rest == ".done"
                || rest.rfind(".offload", 0) == 0)
                continue;
            ::unlink((d + "/" + n).c_str());
        }
    }
    void run_one(const std::string& wav) {
        clear_outputs(wav);
        std::vector<char*> av;
        for (auto& a : argv_) av.push_back(const_cast<char*>(a.c_str()));
        av.push_back(const_cast<char*>(wav.c_str()));
        av.push_back(nullptr);
        posix_spawnattr_t at;
        posix_spawnattr_init(&at);
        sigset_t none, def;
        sigemptyset(&none);
        sigemptyset(&def);
        for (int sg : {SIGTERM, SIGINT, SIGHUP, SIGCHLD, SIGPIPE}) sigaddset(&def, sg);
        posix_spawnattr_setsigmask(&at, &none);
        posix_spawnattr_setsigdefault(&at, &def);
        posix_spawnattr_setpgroup(&at, 0);
        posix_spawnattr_setflags(&at, POSIX_SPAWN_SETSIGMASK | POSIX_SPAWN_SETSIGDEF | POSIX_SPAWN_SETPGROUP);
        posix_spawn_file_actions_t fa;
        posix_spawn_file_actions_init(&fa);
        posix_spawn_file_actions_addopen(&fa, STDIN_FILENO, "/dev/null", O_RDONLY, 0);
        posix_spawn_file_actions_adddup2(&fa, STDERR_FILENO, STDOUT_FILENO);  // not into the word log
        pid_t pid;
        int e = posix_spawnp(&pid, av[0], &fa, &at, av.data(), environ);
        posix_spawn_file_actions_destroy(&fa);
        posix_spawnattr_destroy(&at);
        if (e != 0) {
            std::fprintf(stderr, "ale-engine: --on-capture: cannot run %s: %s\n", av[0], std::strerror(e));
            return;
        }
        int st = 0;
        bool killed = false;
        auto t0 = std::chrono::steady_clock::now();
        for (;;) {
            pid_t r = waitpid(pid, &st, WNOHANG);
            if (r == pid || (r < 0 && errno != EINTR)) break;
            if (!killed && std::chrono::steady_clock::now() - t0 > std::chrono::duration<double>(timeout_s_)) {
                ::kill(-pid, SIGKILL);  // the hook and the modems it started
                killed = true;
                while (waitpid(pid, &st, 0) < 0 && errno == EINTR) {}
                break;
            }
            std::this_thread::sleep_for(std::chrono::milliseconds(100));
        }
        if (killed)
            std::fprintf(stderr, "ale-engine: --on-capture killed after %.0f s on %s\n", timeout_s_, wav.c_str());
        else if (!WIFEXITED(st) || WEXITSTATUS(st) != 0)
            std::fprintf(stderr, "ale-engine: --on-capture failed (status %d) on %s\n", st, wav.c_str());
    }
    std::vector<std::string> argv_;
    double timeout_s_ = TIMEOUT_S;
    std::mutex m_;
    std::condition_variable cv_;
    std::deque<Job> q_;
    std::string running_;
    double backlog_s_ = 0;
    std::function<void(const std::string&)> done_;
} capture_hook;

double hook_backlog_s() { return capture_hook.backlog_s(); }
size_t hook_queued() { return capture_hook.queued(); }

// --return-files: what goes back to the front end. A capture is ready once its sidecar is
// written and its verdict is done (or the hook is off, or it has waited STALE_S). Then its
// files (STEM.*, the audio last; a verdict job's own WAV and sidecar, listed in STEM.job,
// are not sent back) are listed in STEM.outbox, synced, and that list is what goes, one
// file at a time: each is deleted here once acknowledged ok, and STEM.done goes last, after
// which STEM.outbox, STEM.job and the job's own files are deleted. A link lost on the way,
// or a file refused (FILE_ACK not ok), leaves the list as it is: the rest goes on the next
// link. Files go only on a front end that takes them (FEAT_FILES): the station's long-lived
// link, not its drain or verdict links.
class Outbox {
public:
    static constexpr double STALE_S = 7200, ACK_S = 120;
    void start() {
        if (!return_files) return;
        std::thread([this] { run(); }).detach();
    }
    void wake() { cv_.notify_all(); }
    void ack(const std::string& name, bool ok) {
        std::lock_guard<std::mutex> lk(m_);
        acks_[name] = ok ? 1 : -1;
        cv_.notify_all();
    }
    size_t waiting() const { return waiting_.load(); }

private:
    static bool regular(const std::string& p) {
        struct stat st;
        return ::stat(p.c_str(), &st) == 0 && S_ISREG(st.st_mode);
    }
    static std::vector<std::string> read_list(const std::string& path) {
        std::vector<std::string> v;
        if (FILE* f = std::fopen(path.c_str(), "re")) {
            char line[512];
            while (std::fgets(line, sizeof line, f)) {
                std::string l(line);
                while (!l.empty() && (l.back() == '\n' || l.back() == '\r')) l.pop_back();
                if (!l.empty() && l[0] != '#') v.push_back(l);
            }
            std::fclose(f);
        }
        return v;
    }
    // The stem the front end knows a verdict job by (STEM.job's "#stem" line), or stem.
    static std::string job_orig(const std::string& d, const std::string& stem) {
        if (FILE* f = std::fopen((d + "/" + stem + ".job").c_str(), "re")) {
            char line[512];
            std::string o;
            if (std::fgets(line, sizeof line, f) && std::strncmp(line, "#stem ", 6) == 0) {
                o = line + 6;
                while (!o.empty() && (o.back() == '\n' || o.back() == '\r')) o.pop_back();
            }
            std::fclose(f);
            if (!o.empty()) return o;
        }
        return stem;
    }
    bool ready(const std::string& dir, const std::string& stem) {
        const std::string b = dir + "/" + stem;
        if (route::file_exists(b + ".outbox")) return true;  // on its way: the rest of its list
        // Files of a capture already returned (a verdict that came late): they go on their own.
        if (!route::file_exists(b + ".wav") && !route::file_exists(b + ".json") && !route::file_exists(b + ".job")
            && !capture_hook.holds(stem))
            return true;
        if (!route::file_exists(b + ".wav") || !route::file_exists(b + ".json")) return false;
        if (route::file_exists(b + ".offload") || route::file_exists(b + ".offload.local")
            || route::file_exists(b + ".offload.sent"))
            return false;
        if (capture_hook.holds(stem)) return false;
        // A mark from a run with a hook: the next engine with a hook runs it. An engine with
        // none (deploy_engine.sh --no-modems) holds it STALE_S from the mark, then returns
        // the capture without a verdict, as it does every capture of its own.
        const std::string mark = dir + "/." + stem + ".pending";
        if (route::file_exists(mark) && (capture_hook.on() || route::unix_s() - route::file_mtime(mark) <= STALE_S))
            return false;
        return !capture_hook.on() || route::file_exists(b + ".modems.json")
               || route::unix_s() - route::file_mtime(b + ".json") > STALE_S;
    }
    // STEM.outbox: the files of the capture that go back, written once and synced; a file of
    // the capture that appears later (a late verdict) is added to it before STEM.done goes.
    static std::vector<std::string> manifest(const std::string& d, const std::string& stem) {
        const std::string mpath = d + "/" + stem + ".outbox";
        std::vector<std::string> theirs = read_list(d + "/" + stem + ".job");
        std::vector<std::string> files = read_list(mpath);
        const bool had = route::file_exists(mpath);
        bool added = false;
        for (auto& n : route::list_dir(d))
            if (route::split_stem(n).first == stem && n != stem + ".job" && n != stem + ".done" && n != stem + ".outbox"
                && n.find(".outbox.tmp") == std::string::npos && n.find(".offload") == std::string::npos
                && std::find(theirs.begin(), theirs.end(), n) == theirs.end() && n.find(".part") == std::string::npos
                && std::find(files.begin(), files.end(), n) == files.end() && regular(d + "/" + n)) {
                files.push_back(n);
                added = true;
            }
        if (had && !added) return files;
        std::stable_partition(files.begin(), files.end(), [](const std::string& n) { return !route::ends_with(n, ".wav"); });
        const std::string tmp = mpath + ".tmp";
        if (FILE* f = std::fopen(tmp.c_str(), "we")) {
            for (auto& n : files) std::fprintf(f, "%s\n", n.c_str());
            std::fflush(f);
            route::fsync_fd(::fileno(f));
            std::fclose(f);
            std::rename(tmp.c_str(), mpath.c_str());
            route::fsync_dir(d);
        }
        return files;
    }
    // Send name and wait for its FILE_ACK. True when acknowledged ok.
    bool send_one(Conn& c, const std::string& path, const std::string& name, uint8_t kind) {
        {
            std::lock_guard<std::mutex> lk(m_);
            acks_.erase(name);
        }
        if (!route::send_file(kind, path, name,
                              [&](uint32_t t, const std::vector<uint8_t>& b) { return c.send(t, b); }))
            return false;
        std::unique_lock<std::mutex> lk(m_);
        cv_.wait_for(lk, std::chrono::duration<double>(ACK_S), [&] { return acks_.count(name) || !c.alive.load(); });
        return acks_.count(name) && acks_[name] == 1;
    }
    // A verdict job whose WAV never came (the link dropped after its sidecar; the station
    // still has the job and sends it whole again): its lone sidecar goes after STALE_S.
    static void drop_orphan_jobs(const std::string& d) {
        for (auto& n : route::list_dir(d)) {
            if (n.empty() || n[0] == '.' || !route::ends_with(n, ".json") || route::ends_with(n, ".modems.json")) continue;
            const std::string stem = route::split_stem(n).first;
            if (route::split_stem(n).second != ".json") continue;
            const std::string b = d + "/" + stem;
            if (route::file_exists(b + ".wav") || route::file_exists(b + ".job")) continue;
            if (route::unix_s() - route::file_mtime(d + "/" + n) <= STALE_S) continue;
            if (::unlink((d + "/" + n).c_str()) == 0)
                std::fprintf(stderr, "ale-engine: verdict job %s: its WAV never came; its sidecar removed (the station "
                             "sends the job again)\n", stem.c_str());
        }
    }
    void run() {
        for (;;) {
            {
                std::unique_lock<std::mutex> lk(m_);
                cv_.wait_for(lk, std::chrono::seconds(5));
            }
            std::vector<std::pair<std::string, std::string>> todo;  // dir, stem
            for (const std::string& d : {capture_dir, capture_fb, capture_dir.empty() ? std::string() : capture_dir + "/jobs",
                                         capture_fb.empty() ? std::string() : capture_fb + "/jobs"}) {
                if (d.empty()) continue;
                if (route::ends_with(d, "/jobs")) drop_orphan_jobs(d);
                std::set<std::string> seen;
                for (auto& n : route::list_dir(d)) {
                    if (n.empty() || n[0] == '.' || n.find(".part") != std::string::npos || !regular(d + "/" + n)) continue;
                    const std::string stem = route::split_stem(n).first;
                    if (seen.insert(stem).second && ready(d, stem)) todo.emplace_back(d, stem);
                }
            }
            waiting_ = todo.size();
            if (todo.empty()) continue;
            auto c = files_conn();
            if (!c) continue;
            for (auto& [d, stem] : todo) {
                if (!c->alive) break;
                const std::vector<std::string> files = manifest(d, stem);
                // A verdict job's files are for the station's own capture of that stem.
                const uint8_t kind = route::file_exists(d + "/" + stem + ".job") ? proto::FILE_VERDICT : proto::FILE_RESULT;
                // A verdict job's results go under the stem the front end knows it by.
                const std::string as = kind == proto::FILE_VERDICT ? job_orig(d, stem) : stem;
                bool ok = true;
                size_t sent = 0;
                for (auto& n : files) {
                    if (!route::file_exists(d + "/" + n)) continue;  // acknowledged on an earlier link
                    ok = send_one(*c, d + "/" + n, as + route::split_stem(n).second, kind);
                    if (!ok) break;
                    ::unlink((d + "/" + n).c_str());
                    ++sent;
                    std::lock_guard<std::mutex> lk(status.m);
                    ++status.returned;
                }
                if (!ok) break;
                const std::string done = d + "/" + stem + ".done";
                if (FILE* f = std::fopen(done.c_str(), "we")) std::fclose(f);
                // Anything of the capture that came while its list was going: added and sent first.
                if (manifest(d, stem).size() != files.size()) continue;
                if (!send_one(*c, done, as + ".done", kind)) break;
                ::unlink(done.c_str());
                for (auto& n : read_list(d + "/" + stem + ".job")) ::unlink((d + "/" + n).c_str());
                ::unlink((d + "/" + stem + ".job").c_str());
                ::unlink((d + "/" + stem + ".outbox").c_str());
                ::unlink((d + "/." + stem + ".pending").c_str());  // a stale mark (an engine with no hook)
                std::fprintf(stderr, "ale-engine: returned %s (%zu file(s) on this link); nothing of it kept here\n",
                             stem.c_str(), sent);
            }
        }
    }
    std::mutex m_;
    std::condition_variable cv_;
    std::map<std::string, int> acks_;
    std::atomic<size_t> waiting_{0};
} outbox;

size_t outbox_waiting() { return outbox.waiting(); }

// Verdict jobs from a front end (FILE_JOB): kept in jobs/ under the capture directory, where
// no capture of our own is ever opened; when the WAV is in (the sidecar comes first),
// STEM.job lists the two and the hook runs.
route::FileSink* job_sink = nullptr;

// Stop on a signal: shut the sockets down so serve() and accept() return normally and the
// visit's captures close on the way out. The signals are blocked in every thread and taken
// by one waiting thread, so nothing runs inside a signal handler.
std::atomic<bool> stopping{false};
std::atomic<int> listen_fd{-1};

void stop_on_signals(const sigset_t& set) {
    std::thread([set] {
        int sig = 0;
        if (sigwait(&set, &sig) != 0) return;
        stopping.store(true);
        std::fprintf(stderr, "ale-engine: signal %d: closing open captures and stopping\n", sig);
        {
            std::lock_guard<std::mutex> lk(conns_m);
            for (auto& [k, c] : conns) ::shutdown(c->fd, SHUT_RDWR);
        }
        int ls = listen_fd.load();
        if (ls >= 0) ::shutdown(ls, SHUT_RDWR);
    }).detach();
}

// One connection's frames, until it ends (any way: the front end hung up, a write
// failed, a bad frame). serve() deals with what is left of the visit. The connection is
// serve()'s: the decoders' word callbacks hold it, and run again when serve() finishes
// the visit.
void serve_frames(Conn& cn, Pool& pool, Visit& v) {
    const int fd = cn.fd;
    std::vector<double> offsets = default_offsets();
    unsigned max_fec = 3;
    std::vector<uint8_t> payload;
    uint32_t type;
    std::vector<int16_t> audio;
    // --pace: the audio of this connection is decoded no sooner than pace_t0 + paced_s / pace.
    std::chrono::steady_clock::time_point pace_t0{};
    double paced_s = 0;

    auto finish_visit = [&] {
        for (auto& r : v.rx) r->finish();
        v.rx.clear();
        v.cap.clear();  // closes any capture still open
    };
    auto unix0_of = [&](size_t c) {  // UTC of audio index 0 of channel c (WWV-corrected)
        const WordPlace& p = v.places[c];
        return v.t_idx0[c] - p.delay_in / p.rate + (v.clk.valid ? v.clk.offset_s : 0);
    };
    auto ack = [&](uint64_t samples, int64_t last) {
        proto::Out o;
        o.put<uint32_t>(v.id);
        o.put<uint64_t>(samples);
        o.put<int64_t>(last);
        o.put<uint32_t>(FEATURES);
        return cn.send(proto::ACK, o.b);
    };
    auto tag_of = [&](size_t c, char* tag, size_t tn, char* extra, size_t en) {
        const WordPlace* p = &v.places[c];
        std::snprintf(tag, tn, "%.1fkHz", p->dial_hz / 1e3);
        auto [svc, label] = channel_of(p->dial_hz);
        std::string chan;  // the channel's service and label (service names: a-z, 0-9 and -)
        if (!svc.empty()) chan += ",\"service\":\"" + svc + "\"";
        if (!label.empty()) chan += ",\"label\":\"" + label + "\"";
        std::snprintf(extra, en, ",\"khz\":%.3f,\"window\":%zu,\"clock\":\"%s\"%s", p->dial_hz / 1e3, p->window,
                      v.clk.valid ? "wwv" : "host", chan.c_str());
    };

    while (proto::recv_frame(fd, type, payload)) {
        { std::lock_guard<std::mutex> lk(status.m); status.last_frame = now_unix(); }
        proto::In in{payload.data(), payload.size()};
        if (type == proto::HELLO) {
            uint32_t ver = in.get<uint32_t>();
            max_fec = in.get<uint32_t>();
            if (max_fec_arg >= 0) max_fec = static_cast<unsigned>(max_fec_arg);
            uint32_t n = in.get<uint32_t>();
            offsets.clear();
            for (uint32_t i = 0; i < n && in.ok; ++i) offsets.push_back(in.get<double>());
            if (in.ok && in.left >= 4) cn.fe_features = in.get<uint32_t>();
            if (!in.ok || ver != proto::VERSION || offsets.empty()) {
                std::fprintf(stderr, "ale-engine: bad HELLO (version %u)\n", ver);
                return;
            }
            std::fprintf(stderr, "ale-engine: front end connected: %zu offsets, max-fec %u, %s decisions%s\n",
                         offsets.size(), max_fec, ale::ALEDecoder::soft_combining() ? "soft" : "hard",
                         cn.fe_features & proto::FEAT_FILES ? ", takes files" : "");

            std::lock_guard<std::mutex> lk(status.m);
            status.connected = true;
            status.connected_since = now_unix();
            ++status.connects;
        } else if (type == proto::VISIT) {
            finish_visit();
            { std::lock_guard<std::mutex> lk(status.m); ++status.visits; }
            v = Visit{};
            v.id = in.get<uint32_t>();
            uint32_t window = in.get<uint32_t>();
            double rate = in.get<double>(), t0 = in.get<double>();
            bool gap = in.get<uint8_t>() != 0;
            v.clk.valid = in.get<uint8_t>() != 0;
            v.clk.offset_s = in.get<double>();
            v.clk.sigma_ms = in.get<double>();
            v.clk.t_unix = in.get<double>();
            v.window = window;
            uint32_t n = in.get<uint32_t>();
            for (uint32_t i = 0; i < n && in.ok; ++i) {
                WordPlace p;
                p.dial_hz = in.get<double>();
                p.decim = in.get<uint32_t>();
                p.delay_in = in.get<double>();
                p.window = window;
                p.visit_t0 = t0;
                p.rate = rate;
                p.gap = gap;
                v.places.push_back(p);
            }
            bool resume = false;
            if (in.ok && in.left >= 9) {  // FEAT_RESUME
                resume = in.get<uint8_t>() != 0;
                v.base = in.get<uint64_t>();
            }
            if (!in.ok) {
                std::fprintf(stderr, "ale-engine: bad VISIT: refused\n");
                ack(proto::ACK_REFUSED, -1);  // the front end sets the job aside rather than send it again
                return;
            }
            v.pos = v.base;
            for (auto& p : v.places) v.t_idx0.push_back(p.visit_t0 - static_cast<double>(v.base) * p.decim / p.rate);
            // The visit a link lost, back: its captures go on.
            bool cont = false;
            if (resume && !v.t_idx0.empty()) {
                std::lock_guard<std::mutex> lk(park_m);
                for (auto it = parked.begin(); it != parked.end(); ++it)
                    if (it->id == v.id && it->window == v.window && it->cap.size() == v.places.size()
                        && std::fabs(it->t_idx0 - v.t_idx0[0]) < 1e-3) {
                        v.cap = std::move(it->cap);
                        parked.erase(it);
                        cont = true;
                        break;
                    }
            }
            if (cont) {
                for (auto& dc : v.cap)
                    if (dc) dc->resumed();
                std::fprintf(stderr, "ale-engine: visit %u back after a link loss: its captures go on from audio %.3f s "
                                     "(this link's audio from %.3f s)\n", v.id,
                             v.cap[0] ? v.cap[0]->position() / static_cast<double>(AUDIO_RATE) : 0.0,
                             v.base / static_cast<double>(AUDIO_RATE));
            }
            for (size_t i = 0; i < v.places.size(); ++i) {
                WordPlace* pp = &v.places[i];
                ClockFix* cp = &v.clk;
                SvcCaptures* sc = service_caps(pp->dial_hz);
                if (!cont) v.cap.push_back((sc ? sc->dir : capture_dir).empty() ? nullptr : std::make_unique<DataCapture>());
                DataCapture* dc = v.cap[i].get();
                if (dc) {
                    if (sc) dc->set_fallback(sc->fb, [sc](const std::string& d) { svc_capture_io_error(sc, d); });
                    else dc->set_fallback(capture_fb, capture_io_error);
                    dc->on_close([](const std::string& wav) {
                        if (capture_hook.on()) capture_hook.add(wav);
                        else outbox.wake();
                    });
                }
                v.rx.push_back(std::make_unique<AleReceiver>(
                    offsets, max_fec, [&, pp, cp, dc](const ale::ALEWord& w, uint64_t s8, double off) {
                        // An ALE call on this channel: a link, likely followed by data.
                        if (dc && w.type == ale::PreambleType::TO)
                            dc->link_seen(static_cast<double>(v.rx_at + s8) / AUDIO_RATE);
                        if (dc) dc->ale_word(off);  // the modems are told where the station sits
                        std::string j = word_json(w, s8, off, *pp, *cp, tag.c_str());
                        {
                            std::lock_guard<std::mutex> sl(status.m);
                            ++status.words;
                            status.last_word = now_unix();
                        }
                        {
                            std::lock_guard<std::mutex> lk(out_m);
                            std::printf("%s\n", j.c_str());
                            std::fflush(stdout);
                        }
                        cn.send(proto::WORD, std::vector<uint8_t>(j.begin(), j.end()));
                    }));
            }
        } else if (type == proto::AUDIO) {
            uint32_t id = in.get<uint32_t>(), n = in.get<uint32_t>();
            const uint8_t flags = in.get<uint8_t>();
            if (!in.ok || id != v.id || in.left != static_cast<size_t>(n) * 2 * v.rx.size()) {
                std::fprintf(stderr, "ale-engine: bad AUDIO: refused\n");
                ack(proto::ACK_REFUSED, -1);
                return;
            }
            const bool gap = flags & proto::AUDIO_GAP, backfill = flags & proto::AUDIO_BACKFILL;
            if (gap) for (auto& p : v.places) p.gap = true;
            // The decoders start with the first audio that is not backfill; their words are
            // timed from there.
            if (!backfill && v.rx_at == UINT64_MAX) {
                v.rx_at = v.pos;
                for (size_t c = 0; c < v.places.size(); ++c)
                    v.places[c].visit_t0 = v.t_idx0[c] + static_cast<double>(v.rx_at) * v.places[c].decim / v.places[c].rate;
            }
            // The samples start 9 bytes into the frame, at an odd address: copied into an
            // aligned buffer before anything reads them as int16_t (UBSan: misaligned load).
            std::vector<int16_t> audio(in.left / 2);
            std::memcpy(audio.data(), in.p, audio.size() * sizeof(int16_t));
            const int16_t* base = audio.data();
            std::vector<std::function<void()>> tasks;
            const uint64_t idx = v.pos, rx_at = v.rx_at;
            for (size_t c = 0; c < v.rx.size(); ++c) {
                AleReceiver* r = v.rx[c].get();
                DataCapture* dc = v.cap[c].get();
                const int16_t* a = base + c * n;
                const double unix0 = unix0_of(c);
                char tag[32], extra[320];
                tag_of(c, tag, sizeof tag, extra, sizeof extra);
                std::string t(tag), e(extra);
                SvcCaptures* sc = service_caps(v.places[c].dial_hz);
                tasks.push_back([r, dc, a, n, idx, rx_at, backfill, unix0, t, e, sc] {
                    if (!backfill) r->push(a, n);
                    if (dc) {
                        uint64_t act;
                        // rx positions count from rx_at.
                        const bool ale_busy = !backfill && r->last_activity(act)
                                              && static_cast<double>(idx + n - rx_at) - static_cast<double>(act) < 1.5 * AUDIO_RATE;
                        dc->push(a, n, idx, unix0, sc ? sc->now() : cap_dir_now(), t, e, ale_busy);
                    }
                });
            }
            pool.run(tasks);
            if (pace > 0 && !backfill) {
                if (paced_s == 0) pace_t0 = std::chrono::steady_clock::now();
                paced_s += n / static_cast<double>(AUDIO_RATE);
                std::this_thread::sleep_until(pace_t0 + std::chrono::duration_cast<std::chrono::steady_clock::duration>(
                                                            std::chrono::duration<double>(paced_s / pace)));
            }
            v.pos += n;
            { std::lock_guard<std::mutex> lk(status.m); status.audio_s += static_cast<double>(n) * v.rx.size() / AUDIO_RATE; }
            // Activity and samples count from the start of this link's audio (base).
            int64_t last = -1;
            if (v.rx_at != UINT64_MAX)
                for (auto& r : v.rx) {
                    uint64_t s8;
                    if (r->last_activity(s8)) last = std::max<int64_t>(last, static_cast<int64_t>(v.rx_at - v.base + s8));
                }
            // A capture in progress holds the window too: the front end stays while
            // the data transmission goes on.
            for (auto& dc : v.cap)
                if (dc && (dc->active() || dc->voice_active())) last = static_cast<int64_t>(v.pos - v.base);
            if (!ack(v.pos - v.base, last)) return;
        } else if (type == proto::LOSS) {
            uint32_t id = in.get<uint32_t>(), n = in.get<uint32_t>();
            const uint8_t kind = in.get<uint8_t>();
            if (!in.ok || id != v.id) {
                std::fprintf(stderr, "ale-engine: bad LOSS: refused\n");
                ack(proto::ACK_REFUSED, -1);
                return;
            }
            const bool skipped = kind == proto::LOSS_SKIPPED;
            std::vector<std::function<void()>> tasks;
            const uint64_t idx = v.pos;
            const bool decoding = v.rx_at != UINT64_MAX;
            static const std::vector<int16_t> zeros(AUDIO_RATE);
            for (size_t c = 0; c < v.rx.size(); ++c) {
                AleReceiver* r = v.rx[c].get();
                DataCapture* dc = v.cap[c].get();
                const double unix0 = unix0_of(c);
                char tag[32], extra[320];
                tag_of(c, tag, sizeof tag, extra, sizeof extra);
                std::string t(tag), e(extra);
                SvcCaptures* sc = service_caps(v.places[c].dial_hz);
                tasks.push_back([r, dc, n, idx, skipped, decoding, unix0, t, e, sc] {
                    // The decoders count samples: zeros keep their words on time.
                    if (decoding) {
                        r->mark_input_loss(n);
                        if (skipped)
                            for (uint32_t k = 0; k < n; k += AUDIO_RATE)
                                r->push(zeros.data(), std::min<uint32_t>(AUDIO_RATE, n - k));
                    }
                    if (dc) dc->lose(idx, n, !skipped, unix0, sc ? sc->now() : cap_dir_now(), t, e);
                });
            }
            pool.run(tasks);
            if (skipped) v.pos += n;
        } else if (type == proto::RECORD) {
            uint32_t id = in.get<uint32_t>(), n = in.get<uint32_t>();
            for (uint32_t i = 0; i < n && in.ok; ++i) {
                uint32_t c = in.get<uint32_t>();
                uint8_t len = in.get<uint8_t>();
                std::string label;
                for (uint8_t j = 0; j < len && in.ok; ++j) label += static_cast<char>(in.get<uint8_t>());
                if (in.ok && id == v.id && c < v.cap.size() && v.cap[c]) {
                    // "+voice:LABEL": capture voice on this channel when it is on air,
                    // otherwise record the whole visit.
                    if (label.rfind("+voice:", 0) == 0) {
                        v.cap[c]->enable_voice();
                    } else {
                        v.cap[c]->force(label);
                        std::fprintf(stderr, "ale-engine: visit %u: recording channel %u (%s)\n", id, c, label.c_str());
                    }
                }
            }
        } else if (type == proto::STATUS) {
            std::string js(payload.begin(), payload.end());
            if (!js.empty() && js.front() == '{' && js.back() == '}') {
                std::lock_guard<std::mutex> lk(status.m);
                status.front_end = js;
            }
        } else if (type == proto::FILE) {
            // A verdict job's file (FILE_JOB), when this engine runs them: it takes verdict jobs
            // only with a hook to run them (--return-files and --on-capture). Otherwise it
            // refuses the job (FILE_ACK not ok, once, at the file's first frame), so the station
            // keeps it and runs it itself.
            std::vector<uint8_t> back;
            if (return_files && job_sink && capture_hook.on()) {
                job_sink->frame(payload, back);
            } else {
                route::FileMsg fm;
                if (route::parse_file(payload, fm) && fm.offset == 0) back = route::file_ack(fm.kind, fm.name, false);
            }
            if (!back.empty() && !cn.send(proto::FILE_ACK, back)) return;
        } else if (type == proto::FILE_ACK) {
            uint8_t kind;
            std::string name;
            bool ok;
            if (route::parse_file_ack(payload, kind, name, ok)) outbox.ack(name, ok);
        } else if (type == proto::END) {
            finish_visit();  // prints and sends the visit's last words
            // Ack with samples = all ones: "visit finished, every word sent". The END for
            // visit 0 is the front end's probe: its ACK carries FEATURES too. Files go only
            // after it, so a front end reading for its probe's ACK does not skip any.
            if (!ack(UINT64_MAX, -1)) return;
            if (!cn.probed.exchange(true) && (cn.fe_features & proto::FEAT_FILES)) outbox.wake();
        } else {
            std::fprintf(stderr, "ale-engine: unknown frame %u\n", type);
            return;
        }
    }
}

void serve(std::shared_ptr<Conn> cn, Pool& pool) {
    Visit v;
    serve_frames(*cn, pool, v);
    // The link is gone. A visit with a capture open keeps it for the visit's return,
    // unless the engine is stopping. Its last words go nowhere: the front end decodes
    // what the engine had not acknowledged.
    {
        std::lock_guard<std::mutex> lk(cn->wmtx);
        cn->alive = false;  // no more frames out: the outbox and the word callbacks stop here
    }
    outbox.wake();
    for (auto& r : v.rx) r->finish();
    v.rx.clear();
    bool open = false;
    for (auto& dc : v.cap) open = open || (dc && dc->active());
    if (open && !stopping.load() && !v.t_idx0.empty()) {
        Parked p;
        p.id = v.id;
        p.window = v.window;
        p.t_idx0 = v.t_idx0[0];
        p.cap = std::move(v.cap);
        p.at = std::chrono::steady_clock::now();
        std::fprintf(stderr, "ale-engine: visit %u: link lost with a capture open: kept for its return "
                             "(at most %.0f s; audio to %.3f s)\n", v.id, PARK_S,
                     p.cap[0] ? p.cap[0]->position() / static_cast<double>(AUDIO_RATE) : 0.0);
        std::lock_guard<std::mutex> lk(park_m);
        parked.push_back(std::move(p));
    }
    v.cap.clear();  // closes any capture still open
}

}  // namespace

int main(int argc, char** argv) {
    std::string listen_at, status_path, on_capture;
    double on_capture_timeout = 0;
    unsigned threads = std::thread::hardware_concurrency();
    for (int i = 1; i < argc; ++i) {
        if (!std::strcmp(argv[i], "--listen") && i + 1 < argc) listen_at = argv[++i];
        else if (!std::strcmp(argv[i], "--threads") && i + 1 < argc) threads = static_cast<unsigned>(std::atoi(argv[++i]));
        else if (!std::strcmp(argv[i], "--status") && i + 1 < argc) status_path = argv[++i];
        else if (!std::strcmp(argv[i], "--captures") && i + 1 < argc) capture_dir = argv[++i];
        else if (!std::strcmp(argv[i], "--on-capture") && i + 1 < argc) on_capture = argv[++i];
        else if (!std::strcmp(argv[i], "--on-capture-timeout") && i + 1 < argc) on_capture_timeout = std::atof(argv[++i]);
        else if (!std::strcmp(argv[i], "--pace") && i + 1 < argc) pace = std::atof(argv[++i]);
        else if (!std::strcmp(argv[i], "--soft")) ale::ALEDecoder::set_soft_combining(true);
        else if (!std::strcmp(argv[i], "--tag") && i + 1 < argc) tag = argv[++i];
        else if (!std::strcmp(argv[i], "--captures-fallback") && i + 1 < argc) capture_fb = argv[++i];
        else if (!std::strcmp(argv[i], "--service-plan") && i + 2 < argc) {
            std::string err, sv = argv[i + 1], path = argv[i + 2];
            i += 2;
            if (!load_service_plan(sv, path, err)) { std::fprintf(stderr, "ale-engine: --service-plan: %s\n", err.c_str()); return 2; }
        }
        else if (!std::strcmp(argv[i], "--service-captures") && i + 2 < argc) {
            svc_entry(argv[i + 1]).dir = argv[i + 2];
            i += 2;
        }
        else if (!std::strcmp(argv[i], "--service-captures-fallback") && i + 2 < argc) {
            svc_entry(argv[i + 1]).fb = argv[i + 2];
            i += 2;
        }
        else if (!std::strcmp(argv[i], "--local-only") && i + 1 < argc) svc_entry(argv[++i]).local_only = true;
        else if (!std::strcmp(argv[i], "--offload-after") && i + 1 < argc) offload_after = std::atof(argv[++i]);
        else if (!std::strcmp(argv[i], "--return-files")) return_files = true;
        else if (!std::strcmp(argv[i], "--max-fec") && i + 1 < argc) {
            char* end = nullptr;
            long v = std::strtol(argv[++i], &end, 10);
            if (*end || v < 0 || v > 24) { std::fprintf(stderr, "ale-engine: --max-fec takes 0..24\n"); return 2; }
            max_fec_arg = static_cast<int>(v);
        }
        else if (!std::strcmp(argv[i], "-h") || !std::strcmp(argv[i], "--help")) { usage(); return 0; }
        else { usage(); return 2; }
    }
    if (listen_at.empty()) { usage(); return 2; }
    if (tag.empty() || tag.find_first_of("\"\\") != std::string::npos) {
        std::fprintf(stderr, "ale-engine: --tag takes a plain name\n");
        return 2;
    }
    if ((return_files || offload_after > 0) && capture_dir.empty()) {
        std::fprintf(stderr, "ale-engine: --return-files and --offload-after need --captures\n");
        return 2;
    }
    if (!capture_dir.empty() && !route::mkdirs(capture_dir) && !capture_fb.empty()) capture_io_error(capture_dir);
    if (!capture_fb.empty()) route::mkdirs(capture_fb);
    for (auto& [sv, sc] : svc_caps) {
        size_t n = 0;
        for (auto& [hz, d] : dial_service) n += d == sv;
        if (n == 0) {
            std::fprintf(stderr, "ale-engine: service %s: --service-captures or --local-only needs its --service-plan\n", sv.c_str());
            return 2;
        }
        if (!sc->dir.empty() && !route::mkdirs(sc->dir) && !sc->fb.empty()) svc_capture_io_error(sc.get(), sc->dir);
        if (!sc->fb.empty()) route::mkdirs(sc->fb);
        std::fprintf(stderr, "ale-engine: service %s: %zu channels: captures %s\n", sv.c_str(), n,
                     sc->dir.empty() ? "never made" : ("to " + sc->dir).c_str());
    }
    // Before any thread starts, so every thread inherits the mask.
    sigset_t stop_set;
    sigemptyset(&stop_set);
    sigaddset(&stop_set, SIGTERM);
    sigaddset(&stop_set, SIGINT);
    sigaddset(&stop_set, SIGHUP);
    pthread_sigmask(SIG_BLOCK, &stop_set, nullptr);
    std::string err;
    int ls = proto::listen_tcp(listen_at, err);
    if (ls < 0) { std::fprintf(stderr, "ale-engine: %s\n", err.c_str()); return 1; }
    listen_fd.store(ls);
    stop_on_signals(stop_set);
    std::fprintf(stderr, "ale-engine: listening on %s, %u threads, %s decisions, words tagged %s%s\n", listen_at.c_str(),
                 threads, ale::ALEDecoder::soft_combining() ? "soft" : "hard", tag.c_str(),
                 return_files ? ", results go back to the front end" : "");
    Pool pool(threads);
    capture_hook.on_done([](const std::string&) { outbox.wake(); });
    capture_hook.start(on_capture, on_capture_timeout);
    // Verdict jobs are kept in jobs/ beside the captures, where no capture is ever opened:
    // a job and a capture of the same stem never meet.
    // Only an engine that takes verdict jobs (--return-files) has jobs/.
    if (return_files && !capture_dir.empty()) route::mkdirs(capture_dir + "/jobs");
    if (return_files && !capture_fb.empty()) route::mkdirs(capture_fb + "/jobs");
    route::FileSink jobs(capture_dir.empty() ? "" : capture_dir + "/jobs", capture_fb.empty() ? "" : capture_fb + "/jobs",
                         [](const std::string& name, const std::string& path) {
        if (!route::ends_with(name, ".wav")) return;
        // The job's files are stored under a stem of their own (STEM.dupN when this engine has
        // a capture STEM): STEM.job lists the names they are stored under, and the stem the
        // station knows them by, which its results go back under.
        const std::string orig = route::split_stem(name).first, d = dir_of(path);
        const std::string stored = route::split_stem(path.substr(path.rfind('/') + 1)).first;
        if (FILE* f = std::fopen((d + "/" + stored + ".job").c_str(), "we")) {
            std::fprintf(f, "#stem %s\n%s.wav\n%s.json\n", orig.c_str(), stored.c_str(), stored.c_str());
            std::fflush(f);
            route::fsync_fd(::fileno(f));
            std::fclose(f);
        }
        std::fprintf(stderr, "ale-engine: verdict job %s in hand%s\n", orig.c_str(),
                     stored != orig ? (" (kept as " + stored + ", beside a capture of our own)").c_str() : "");
        if (capture_hook.on()) capture_hook.add(path, true);
        else outbox.wake();
    });
    job_sink = &jobs;
    {
        const std::vector<std::pair<std::string, bool>> base = {
            {capture_dir, false}, {capture_fb, false}, {capture_dir.empty() ? "" : capture_dir + "/jobs", true},
            {capture_fb.empty() ? "" : capture_fb + "/jobs", true}};
        std::vector<std::pair<std::string, bool>> dirs = base;
        for (auto& [sv, sc] : svc_caps) {
            dirs.push_back({sc->dir, false});
            dirs.push_back({sc->fb, false});
        }
        if (capture_hook.on()) {
            capture_hook.requeue_marked(dirs);
        } else {
            // No hook here. A capture marked by a run with a hook still owes its verdict: its
            // mark stays, and so does the capture (the outbox and the catch-up wait on it), for
            // the next engine with a hook (which queues it again) or modem_verdict.py
            // --pending DIR --marked.
            int n = 0;
            for (auto& [d, job] : dirs) {
                if (d.empty()) continue;
                for (auto& f : route::list_dir(d))
                    if (f.size() > 9 && f[0] == '.' && route::ends_with(f, ".pending")) ++n;
            }
            if (n)
                std::fprintf(stderr,
                             "ale-engine: no hook: %d capture(s) marked for a verdict wait for an engine with a hook "
                             "(or modem_verdict.py --pending --marked)\n",
                             n);
        }
    }
    outbox.start();
    if (!status_path.empty())
        std::thread([status_path] {
            for (;;) {
                write_status(status_path);
                std::this_thread::sleep_for(std::chrono::seconds(10));
            }
        }).detach();
    std::atomic<int> serving{0};
    for (;;) {
        // Wait for the next front end, closing kept captures whose visit did not come back.
        pollfd pl{ls, POLLIN, 0};
        int pr = ::poll(&pl, 1, 5000);
        unpark_old(false, "the visit did not come back");
        if (pr == 0) continue;
        if (pr < 0 && errno == EINTR) continue;
        int fd = ::accept4(ls, nullptr, nullptr, SOCK_CLOEXEC);  // not inherited by --on-capture
        if (fd < 0) {
            if (stopping.load()) break;
            if (errno == EINTR) continue;
            std::perror("ale-engine: accept");
            return 1;
        }
        int one = 1;
        setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof one);
        auto cn = std::make_shared<Conn>();
        cn->fd = fd;
        {
            std::lock_guard<std::mutex> lk(conns_m);
            cn->serial = ++conn_serial;
            conns[cn->serial] = cn;
            ++serving;
        }
        {
            std::lock_guard<std::mutex> lk(status.m);
            status.conns = static_cast<int>(serving.load());
        }
        if (stopping.load()) ::shutdown(fd, SHUT_RDWR);  // the signal came before the store
        std::thread([cn, &pool, &serving] {
            serve(cn, pool);  // returns with the visit finished and its captures closed (or kept)
            {
                std::lock_guard<std::mutex> lk(cn->wmtx);
                ::close(cn->fd);
            }
            {
                std::lock_guard<std::mutex> lk(conns_m);
                conns.erase(cn->serial);
                --serving;
            }
            {
                std::lock_guard<std::mutex> lk(status.m);
                status.conns = serving.load();
                status.connected = status.conns > 0;
            }
            conns_cv.notify_all();
            if (!stopping.load()) std::fprintf(stderr, "ale-engine: front end disconnected; waiting for the next\n");
        }).detach();
    }
    // Every connection's visit finished and its captures closed before the exit.
    {
        std::unique_lock<std::mutex> lk(conns_m);
        conns_cv.wait_for(lk, std::chrono::seconds(60), [&] { return serving.load() == 0; });
    }
    unpark_old(true, "the engine is stopping");
    std::fprintf(stderr, "ale-engine: stopped\n");
    std::fflush(nullptr);
    // The status writer and pool threads are still running: leave without destructors.
    std::_Exit(0);
}
