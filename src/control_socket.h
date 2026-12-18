// SPDX-License-Identifier: GPL-3.0-or-later
//
// ale-scan's local control socket: a Unix stream socket that takes one text command
// per line and answers each with one JSON line.
//
//   status                     the scanner's state
//   hold WINDOW [SECONDS]      stay on plan window WINDOW (1-based), until release or SECONDS
//   release                    scan again
//   record CHANNEL SECONDS     hold CHANNEL's window and have the engine record CHANNEL
//                              (CHANNEL: its dial in kHz, or its plan label)
//   plan NAME                  switch to plan NAME (in the plan directory) without a restart
//   reload-identity            read the own-address file (--own) again, without a restart
//   trim on|off                scan only the automatic-control channels of the plan's trimmable
//                              services ("trimmable S"), or all again
//   cues SEQ                   the calls to this station's own address heard since cue SEQ (0: all
//                              kept): TO words with an own address's first word (src/scan_cue.h)
//
// The server runs on a thread of its own, at a lower priority, and never touches the
// radio path: the handler it calls only reads a snapshot and posts orders that the scan
// loop takes at its own pace. The socket is made mode 0600 and a peer whose uid is not
// ours is refused (SO_PEERCRED), so only the local user can give orders. With
// set_peer_unit (ale-scan --control-peer-unit), only a peer in that system unit's control
// group is served: the station controller, whose driver this is (docs/station-controller.md,
// "The scanner's socket").
//
// Parser and server are here, with no ale-scan types, so tests/control_socket_test.cpp
// can test them alone.

#pragma once

#include <atomic>
#include <cerrno>
#include <cmath>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <ctime>
#include <functional>
#include <sstream>
#include <string>
#include <thread>
#include <vector>

#include <fcntl.h>
#include <poll.h>
#include <sys/resource.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <sys/un.h>
#include <unistd.h>

namespace gale::ctl {

constexpr size_t MAX_LINE = 512;       // a longer line is refused and the client dropped
constexpr size_t MAX_CLIENTS = 4;      // one more is told "busy" and dropped
constexpr double IDLE_DROP_S = 120;    // a client silent this long is dropped
constexpr double LINE_DROP_S = 5;      // a line not finished this long after its first byte: dropped
constexpr double DEFAULT_HOLD_S = 600; // hold without SECONDS
constexpr double MAX_HOLD_S = 900;     // every hold ends: hold and record SECONDS at most 15 min
constexpr double MAX_RECORD_S = 900;

enum class Op { Status, Hold, Release, Record, Plan, ReloadIdentity, Trim, Cues };

struct Command {
    Op op = Op::Status;
    long window = 0;      // hold: 1-based plan window
    double seconds = 0;   // hold and record: > 0 (hold defaults to DEFAULT_HOLD_S)
    std::string channel;  // record: dial kHz or plan label
    std::string name;     // plan: file name in the plan directory
    bool on = false;      // trim: on or off
    long since = 0;       // cues: the last cue the asker has
};

// Plain decimal only: digits, with at most one '.' between digits; no sign, exponent or hex.
inline bool parse_double(const std::string& s, double& v) {
    if (s.empty() || s.size() > 16) return false;
    int dots = 0, digits = 0;
    for (char c : s) {
        if (c == '.') ++dots;
        else if (c >= '0' && c <= '9') ++digits;
        else return false;
    }
    if (dots > 1 || digits == 0) return false;
    const size_t dot = s.find('.');
    if (dot != std::string::npos && (dot == 0 || dot + 1 == s.size())) return false;  // "5." and ".5" too
    char* end = nullptr;
    errno = 0;
    v = std::strtod(s.c_str(), &end);
    return errno == 0 && end == s.c_str() + s.size() && std::isfinite(v);
}

inline bool parse_long(const std::string& s, long& v) {
    if (s.empty() || s.size() > 9) return false;
    for (char c : s)
        if (c < '0' || c > '9') return false;
    v = std::atol(s.c_str());
    return true;
}

// A plan name or channel label: 1..64 of [A-Za-z0-9._+-], not starting with '.'.
inline bool valid_token(const std::string& s) {
    if (s.empty() || s.size() > 64 || s[0] == '.') return false;
    for (char c : s)
        if (!((c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z') || (c >= '0' && c <= '9') || c == '.' ||
              c == '_' || c == '-' || c == '+'))
            return false;
    return true;
}

inline const char* usage_text() {
    return "commands: status | hold WINDOW [SECONDS] | release | record CHANNEL SECONDS | plan NAME | reload-identity | "
           "trim on|off | cues SEQ";
}

// One command line (no newline). False, with err set, for anything malformed.
inline bool parse(const std::string& line, Command& c, std::string& err) {
    std::istringstream in(line);
    std::vector<std::string> t;
    std::string w;
    while (in >> w) t.push_back(w);
    c = Command{};
    if (t.empty()) { err = "empty command"; return false; }
    const std::string& k = t[0];
    if (k == "status" || k == "release" || k == "reload-identity") {
        if (t.size() != 1) { err = k + " takes no arguments"; return false; }
        c.op = k == "status" ? Op::Status : k == "release" ? Op::Release : Op::ReloadIdentity;
        return true;
    }
    if (k == "hold") {
        if (t.size() < 2 || t.size() > 3) { err = "usage: hold WINDOW [SECONDS]"; return false; }
        if (!parse_long(t[1], c.window) || c.window < 1) { err = "hold: WINDOW must be a whole number from 1"; return false; }
        c.seconds = DEFAULT_HOLD_S;
        if (t.size() == 3 && (!parse_double(t[2], c.seconds) || c.seconds <= 0 || c.seconds > MAX_HOLD_S)) {
            err = "hold: SECONDS must be above 0 and at most 900";
            return false;
        }
        c.op = Op::Hold;
        return true;
    }
    if (k == "record") {
        if (t.size() != 3) { err = "usage: record CHANNEL SECONDS"; return false; }
        if (!valid_token(t[1])) { err = "record: CHANNEL must be a dial in kHz or a plan label"; return false; }
        if (!parse_double(t[2], c.seconds) || c.seconds <= 0 || c.seconds > MAX_RECORD_S) {
            err = "record: SECONDS must be above 0 and at most 900";
            return false;
        }
        c.channel = t[1];
        c.op = Op::Record;
        return true;
    }
    if (k == "plan") {
        if (t.size() != 2) { err = "usage: plan NAME"; return false; }
        if (!valid_token(t[1])) { err = "plan: NAME must be a file name ([A-Za-z0-9._+-], no path)"; return false; }
        c.name = t[1];
        c.op = Op::Plan;
        return true;
    }
    if (k == "trim") {
        if (t.size() != 2 || (t[1] != "on" && t[1] != "off")) { err = "usage: trim on|off"; return false; }
        c.on = t[1] == "on";
        c.op = Op::Trim;
        return true;
    }
    if (k == "cues") {
        if (t.size() != 2 || !parse_long(t[1], c.since) || c.since < 0) { err = "usage: cues SEQ (a whole number from 0)"; return false; }
        c.op = Op::Cues;
        return true;
    }
    err = "unknown command \"" + (k.size() > 32 ? k.substr(0, 32) : k) + "\"; " + usage_text();
    return false;
}

// A JSON string literal.
inline std::string json_str(const std::string& s) {
    std::string o = "\"";
    for (unsigned char ch : s) {
        if (ch == '"' || ch == '\\') { o += '\\'; o += static_cast<char>(ch); }
        else if (ch < 0x20 || ch >= 0x7f) { char b[8]; std::snprintf(b, sizeof b, "\\u%04x", ch); o += b; }
        else o += static_cast<char>(ch);
    }
    return o + "\"";
}

inline std::string error_reply(const std::string& err) { return "{\"ok\":false,\"error\":" + json_str(err) + "}"; }

inline double mono_s() {
    timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return ts.tv_sec + ts.tv_nsec / 1e9;
}

// For a step that must land once scanning is over (ale-scan's last publish,
// "stopping"): call `attempt` (true when it landed) every millisecond for at most
// `secs`. The control thread holds the lock only to copy or post, so it lands within
// microseconds; the bound keeps a stuck peer from holding up the exit.
template <class F>
bool retry_within(double secs, F&& attempt) {
    const double end = mono_s() + secs;
    for (;;) {
        if (attempt()) return true;
        if (mono_s() >= end) return false;
        ::usleep(1000);
    }
}

// The control group a process is in: the "0::" line of /proc/PID/cgroup, and no other line.
// "" when it cannot be read.
inline std::string peer_cgroup_of(pid_t pid) {
    char path[64];
    std::snprintf(path, sizeof path, "/proc/%d/cgroup", static_cast<int>(pid));
    FILE* f = std::fopen(path, "re");
    if (!f) return "";
    char line[1024];
    std::string got;
    while (std::fgets(line, sizeof line, f)) {
        if (std::strncmp(line, "0::", 3) != 0) continue;
        got = line + 3;
        while (!got.empty() && (got.back() == '\n' || got.back() == '\r')) got.pop_back();
        break;
    }
    std::fclose(f);
    return got;
}

// A systemd system unit's control group: /system.slice/UNIT. No user can make a group there.
// "" for a name that is not NAME.service with NAME of [A-Za-z0-9:_.@-].
inline std::string system_unit_cgroup(const std::string& unit) {
    const std::string suf = ".service";
    if (unit.size() <= suf.size() || unit.size() > 128 || unit.compare(unit.size() - suf.size(), suf.size(), suf) != 0)
        return "";
    for (char c : unit)
        if (!((c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z') || (c >= '0' && c <= '9') || c == ':' || c == '_' ||
              c == '.' || c == '@' || c == '-'))
            return "";
    return "/system.slice/" + unit;
}

class Server {
public:
    // Only a peer in this system unit's control group is served (on top of the uid check).
    // False for a name that is not a unit's. Call before start().
    bool set_peer_unit(const std::string& unit) {
        peer_cgroup_ = system_unit_cgroup(unit);
        return !peer_cgroup_.empty();
    }

    // Called on the server's thread with one command line; returns the reply (one line).
    using Handler = std::function<std::string(const std::string& line)>;

    ~Server() { stop(); }

    // Listen at path. A stale socket file left by a dead process is replaced; a socket
    // something still answers on, or any other kind of file, is refused.
    bool start(const std::string& path, Handler h, std::string& err) {
        sockaddr_un addr{};
        addr.sun_family = AF_UNIX;
        if (path.empty() || path.size() >= sizeof addr.sun_path) { err = "control socket path empty or too long"; return false; }
        std::memcpy(addr.sun_path, path.c_str(), path.size() + 1);
        struct stat st;
        if (::lstat(path.c_str(), &st) == 0) {
            if (!S_ISSOCK(st.st_mode)) { err = path + ": exists and is not a socket"; return false; }
            int probe = ::socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0);
            bool live = probe >= 0 && ::connect(probe, reinterpret_cast<sockaddr*>(&addr), sizeof addr) == 0;
            if (probe >= 0) ::close(probe);
            if (live) { err = path + ": another process is listening there"; return false; }
            ::unlink(path.c_str());
        }
        int fd = ::socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC | SOCK_NONBLOCK, 0);
        if (fd < 0) { err = std::string("control socket: ") + std::strerror(errno); return false; }
        const mode_t old = ::umask(0177);  // the socket file is born 0600
        int rc = ::bind(fd, reinterpret_cast<sockaddr*>(&addr), sizeof addr);
        ::umask(old);
        if (rc != 0 || ::chmod(path.c_str(), 0600) != 0 || ::listen(fd, 4) != 0) {
            err = path + ": " + std::strerror(errno);
            ::close(fd);
            return false;
        }
        if (::pipe2(wake_, O_CLOEXEC | O_NONBLOCK) != 0) {
            err = std::string("control socket pipe: ") + std::strerror(errno);
            ::close(fd);
            ::unlink(path.c_str());
            return false;
        }
        lfd_ = fd;
        path_ = path;
        handler_ = std::move(h);
        thr_ = std::thread([this] {
            // Nothing from this thread may reach std::terminate: the server stops, the scanner goes on.
            try {
                loop();
            } catch (const std::exception& e) {
                std::fprintf(stderr, "control socket: stopped: %s\n", e.what());
            } catch (...) {
                std::fprintf(stderr, "control socket: stopped: unknown error\n");
            }
        });
        return true;
    }

    void stop() {
        if (!thr_.joinable()) return;
        char b = 1;
        (void)!::write(wake_[1], &b, 1);
        thr_.join();
        for (auto& c : clients_) ::close(c.fd);
        clients_.clear();
        ::close(lfd_);
        ::close(wake_[0]);
        ::close(wake_[1]);
        ::unlink(path_.c_str());
        lfd_ = -1;
    }

    const std::string& path() const { return path_; }
    unsigned long refused_peers() const { return refused_.load(); }

private:
    struct Client {
        int fd;
        std::string buf;
        double last;
        double line_start = 0;  // when buf's first byte came (buf non-empty)
    };

    static bool send_line(int fd, const std::string& s) {
        std::string l = s + "\n";
        ssize_t n = ::send(fd, l.data(), l.size(), MSG_NOSIGNAL | MSG_DONTWAIT);
        return n == static_cast<ssize_t>(l.size());  // a reader that does not keep up is dropped
    }

    bool peer_is_us(int fd) {
        ucred cr{};
        socklen_t len = sizeof cr;
        if (::getsockopt(fd, SOL_SOCKET, SO_PEERCRED, &cr, &len) != 0 || cr.uid != ::geteuid()) return false;
        if (peer_cgroup_.empty()) return true;
        return peer_cgroup_of(cr.pid) == peer_cgroup_;
    }

    std::string peer_cgroup_;  // set_peer_unit(): the one control group a peer may be in

    void loop() {
        // Below the scan loop and the decoders: a plan switch's filter design must not
        // take CPU from the radio path.
        ::setpriority(PRIO_PROCESS, static_cast<id_t>(::syscall(SYS_gettid)), 10);
        for (;;) {
            std::vector<pollfd> p;
            p.push_back({wake_[0], POLLIN, 0});
            p.push_back({lfd_, POLLIN, 0});
            for (auto& c : clients_) p.push_back({c.fd, POLLIN, 0});
            int r = ::poll(p.data(), p.size(), 1000);
            if (r < 0 && errno != EINTR) {
                std::fprintf(stderr, "control socket: poll failed (%s): stopped\n", std::strerror(errno));
                return;
            }
            if (p[0].revents) return;
            const double now = mono_s();
            std::vector<Client> keep;
            for (size_t i = 0; i < clients_.size(); ++i) {
                Client& c = clients_[i];
                bool alive = true;
                const short ev = i + 2 < p.size() ? p[i + 2].revents : 0;
                if (ev & (POLLIN | POLLHUP | POLLERR)) {
                    char b[1024];
                    ssize_t n = ::recv(c.fd, b, sizeof b, MSG_DONTWAIT);
                    if (n > 0) {
                        c.last = now;
                        if (c.buf.empty()) c.line_start = now;
                        c.buf.append(b, static_cast<size_t>(n));
                        size_t nl;
                        bool finished = false;
                        while (alive && (nl = c.buf.find('\n')) != std::string::npos) {
                            std::string line = c.buf.substr(0, nl);
                            c.buf.erase(0, nl + 1);
                            finished = true;
                            if (!line.empty() && line.back() == '\r') line.pop_back();
                            if (line.find_first_not_of(" \t") == std::string::npos) continue;
                            if (line.size() > MAX_LINE) {
                                send_line(c.fd, error_reply("line too long"));
                                alive = false;
                                break;
                            }
                            std::string reply;
                            try {
                                reply = handler_(line);
                            } catch (const std::exception& e) {
                                reply = error_reply(std::string("internal error: ") + e.what());
                            } catch (...) {
                                reply = error_reply("internal error");
                            }
                            if (!send_line(c.fd, reply)) alive = false;
                        }
                        if (alive && c.buf.size() > MAX_LINE) {
                            send_line(c.fd, error_reply("line too long"));
                            alive = false;
                        }
                        if (finished) c.line_start = now;  // what is left began in this read
                    } else if (n == 0 || (errno != EAGAIN && errno != EWOULDBLOCK && errno != EINTR)) {
                        alive = false;
                    }
                }
                if (alive && now - c.last > IDLE_DROP_S) alive = false;
                if (alive && !c.buf.empty() && now - c.line_start > LINE_DROP_S) {
                    send_line(c.fd, error_reply("line not finished in time"));
                    alive = false;
                }
                if (alive) keep.push_back(std::move(c));
                else ::close(c.fd);
            }
            clients_.swap(keep);
            // After the hang-ups above, so a place just freed can be taken.
            if (p[1].revents & POLLIN) {
                int fd;
                while ((fd = ::accept4(lfd_, nullptr, nullptr, SOCK_CLOEXEC | SOCK_NONBLOCK)) >= 0) {
                    if (!peer_is_us(fd)) {
                        ++refused_;
                        ::close(fd);
                    } else if (clients_.size() >= MAX_CLIENTS) {
                        send_line(fd, error_reply("busy: too many control clients"));
                        ::close(fd);
                    } else {
                        clients_.push_back({fd, {}, now});
                    }
                }
            }
        }
    }

    int lfd_ = -1;
    int wake_[2] = {-1, -1};
    std::string path_;
    Handler handler_;
    std::thread thr_;
    std::vector<Client> clients_;
    std::atomic<unsigned long> refused_{0};
};

}  // namespace gale::ctl
