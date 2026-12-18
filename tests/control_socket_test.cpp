// SPDX-License-Identifier: GPL-3.0-or-later
// ale-scan's control socket, off-air (src/control_socket.h): the command parser, and the
// server on a real Unix socket with a stand-in handler.
//   cmake --build build --target control_socket_test && build/control_socket_test [DIR]
// DIR (default $TMPDIR, else the current directory) holds the test sockets; it must not
// be a shared temp directory on Saga.
#include "control_socket.h"
#include "scan_cue.h"
#include "wwv_defer.h"

#include <atomic>
#include <cstdio>
#include <cstdlib>
#include <stdexcept>
#include <mutex>
#include <string>
#include <thread>

#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <unistd.h>

static int fails = 0;
#define CHECK(what, cond)                                                   \
    do {                                                                    \
        if (!(cond)) {                                                      \
            std::printf("FAIL %s (%s:%d)\n", what, __FILE__, __LINE__);     \
            ++fails;                                                        \
        }                                                                   \
    } while (0)

using gale::ctl::Command;
using gale::ctl::Op;

static bool ok(const std::string& l, Command& c) {
    std::string err;
    return gale::ctl::parse(l, c, err);
}
static std::string bad(const std::string& l) {
    Command c;
    std::string err;
    return gale::ctl::parse(l, c, err) ? std::string() : err;
}

static void parser() {
    Command c;
    CHECK("status", ok("status", c) && c.op == Op::Status);
    CHECK("status, spaces", ok("  status \t", c) && c.op == Op::Status);
    CHECK("release", ok("release", c) && c.op == Op::Release);
    CHECK("hold 3: the default", ok("hold 3", c) && c.op == Op::Hold && c.window == 3
                                  && c.seconds == gale::ctl::DEFAULT_HOLD_S);
    CHECK("hold at the cap", ok("hold 1 900", c) && c.seconds == 900);
    CHECK("record at the cap", ok("record 1234.5 900", c) && c.seconds == 900);
    CHECK("hold 2 90", ok("hold 2 90", c) && c.window == 2 && c.seconds == 90);
    CHECK("hold 1 0.5", ok("hold 1 0.5", c) && c.seconds == 0.5);
    CHECK("record kHz", ok("record 1234.5 30", c) && c.op == Op::Record && c.channel == "1234.5" && c.seconds == 30);
    CHECK("record label", ok("record FAKE-NET 5", c) && c.channel == "FAKE-NET");
    CHECK("plan", ok("plan fake_b.plan", c) && c.op == Op::Plan && c.name == "fake_b.plan");
    CHECK("reload-identity", ok("reload-identity", c) && c.op == Op::ReloadIdentity);
    CHECK("reload-identity takes no arguments", !bad("reload-identity N0CALL").empty());
    CHECK("the usage names reload-identity", bad("transmit").find("reload-identity") != std::string::npos);
    CHECK("trim on", ok("trim on", c) && c.op == Op::Trim && c.on);
    CHECK("trim off", ok("trim off", c) && c.op == Op::Trim && !c.on);
    CHECK("trim needs on or off", !bad("trim").empty() && !bad("trim yes").empty() && !bad("trim on off").empty());
    // Every malformed line is an error with a reason, never a throw.
    const char* rejects[] = {
        "", "   ", "Status", "status now", "release 1", "hold", "hold 0", "hold -1", "hold x", "hold 1.5",
        "hold 1 0", "hold 1 -5", "hold 1 nan", "hold 1 inf", "hold 1 1e9", "hold 1 2 3", "hold 9999999999",
        "hold 1 901", "hold 1 86400", "hold 1 0x10", "hold 1 1e2", "hold 1 +5", "hold 1 5.", "hold 1 .5", "hold 1 .", "hold 1 1.2.3",
        "record 1234.5 901", "record 1234.5 0x10", "record 1234.5 1e2",
        "record", "record 1234.5", "record 1234.5 0", "record 1234.5 4000", "record 1234.5 x",
        "record ../x 5", "record a/b 5", "record \"x\" 5", "plan", "plan ../etc/passwd", "plan /abs",
        "plan .hidden", "plan a b", "transmit", "key 1", "\x01\x02", "hold\t1\t1e400",
    };
    for (const char* r : rejects) {
        std::string e = bad(r);
        if (e.empty()) std::printf("FAIL accepted \"%s\"\n", r), ++fails;
    }
    CHECK("unknown names the commands", bad("transmit").find("commands:") != std::string::npos);
    std::string longword(200, 'x');
    CHECK("long unknown word cut", bad(longword).size() < 200);
    CHECK("json_str escapes", gale::ctl::json_str("a\"b\\c\n") == "\"a\\\"b\\\\c\\u000a\"");
    CHECK("error_reply", gale::ctl::error_reply("x") == "{\"ok\":false,\"error\":\"x\"}");
}

static int dial(const std::string& path) {
    int fd = ::socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0);
    sockaddr_un a{};
    a.sun_family = AF_UNIX;
    std::snprintf(a.sun_path, sizeof a.sun_path, "%s", path.c_str());
    if (::connect(fd, reinterpret_cast<sockaddr*>(&a), sizeof a) != 0) { ::close(fd); return -1; }
    timeval tv{2, 0};
    ::setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof tv);
    return fd;
}

// Everything the server sends until it has sent `lines` lines, or closes, or 2 s pass.
static std::string ask(int fd, const std::string& send, int lines = 1) {
    if (!send.empty() && ::send(fd, send.data(), send.size(), MSG_NOSIGNAL) != static_cast<ssize_t>(send.size())) return "";
    std::string got;
    char b[4096];
    int n = 0;
    while (n < lines) {
        ssize_t r = ::recv(fd, b, sizeof b, 0);
        if (r <= 0) break;
        got.append(b, static_cast<size_t>(r));
        n = 0;
        for (char ch : got) n += ch == '\n';
    }
    return got;
}

static bool closed(int fd) {
    char b;
    ssize_t r = ::recv(fd, &b, 1, 0);  // EOF, or a reset when our unread bytes were thrown away
    return r == 0 || (r < 0 && errno != EAGAIN && errno != EWOULDBLOCK);
}

static void server(const std::string& dir) {
    const std::string path = dir + "/control_socket_test.sock";
    ::unlink(path.c_str());
    std::atomic<int> calls{0};
    auto handler = [&](const std::string& line) -> std::string {
        ++calls;
        if (line == "throw") throw std::runtime_error("boom");
        Command c;
        std::string err;
        if (!gale::ctl::parse(line, c, err)) return gale::ctl::error_reply(err);
        return "{\"ok\":true,\"op\":" + std::to_string(static_cast<int>(c.op)) + "}";
    };
    {
        gale::ctl::Server s;
        std::string err;
        CHECK("start", s.start(path, handler, err));
        struct stat st;
        CHECK("socket exists", ::lstat(path.c_str(), &st) == 0 && S_ISSOCK(st.st_mode));
        CHECK("mode 0600", (st.st_mode & 0777) == 0600);

        gale::ctl::Server s2;
        CHECK("second server on a live socket refused", !s2.start(path, handler, err)
                                                        && err.find("another process") != std::string::npos);

        int fd = dial(path);
        CHECK("connect", fd >= 0);
        CHECK("status", ask(fd, "status\n") == "{\"ok\":true,\"op\":0}\n");
        CHECK("CRLF line", ask(fd, "release\r\n") == "{\"ok\":true,\"op\":2}\n");
        CHECK("two lines in one send", ask(fd, "hold 1\nhold 2 5\n", 2) == "{\"ok\":true,\"op\":1}\n{\"ok\":true,\"op\":1}\n");
        ::send(fd, "sta", 3, MSG_NOSIGNAL);
        ::usleep(100000);
        CHECK("line in pieces, rest", ask(fd, "tus\n") == "{\"ok\":true,\"op\":0}\n");
        std::string r = ask(fd, "bogus 1\n");
        CHECK("bad command: error reply", r.rfind("{\"ok\":false,\"error\":\"unknown command", 0) == 0);
        r = ask(fd, "throw\n");
        CHECK("handler throws: error reply", r.find("internal error: boom") != std::string::npos);
        const int before = calls.load();
        CHECK("blank lines ignored", ask(fd, "\n \n\nstatus\n") == "{\"ok\":true,\"op\":0}\n" && calls.load() == before + 1);
        CHECK("still serving after errors", ask(fd, "status\n") == "{\"ok\":true,\"op\":0}\n");
        ::close(fd);

        fd = dial(path);
        r = ask(fd, std::string(2000, 'a'));
        CHECK("over-long line: error", r.find("line too long") != std::string::npos);
        CHECK("over-long line: dropped", closed(fd));
        ::close(fd);

        fd = dial(path);
        r = ask(fd, std::string(600, 'a') + "\n");
        CHECK("long line with newline: error", r.find("line too long") != std::string::npos);
        ::close(fd);

        // Four clients are served; a fifth is told busy.
        int c[5];
        for (int i = 0; i < 4; ++i) {
            c[i] = dial(path);
            CHECK("client i", ask(c[i], "status\n") == "{\"ok\":true,\"op\":0}\n");
        }
        c[4] = dial(path);
        r = ask(c[4], "");
        CHECK("fifth client busy", r.find("busy") != std::string::npos);
        ::close(c[4]);
        ::close(c[0]);  // a client hanging up frees its place
        ::usleep(200000);
        c[0] = dial(path);
        CHECK("place freed", ask(c[0], "status\n") == "{\"ok\":true,\"op\":0}\n");
        for (int i = 0; i < 4; ++i) ::close(c[i]);

        // A line not finished within LINE_DROP_S of its first byte: refused and dropped, so
        // clients sending a byte at a time cannot hold every place.
        fd = dial(path);
        ::send(fd, "s", 1, MSG_NOSIGNAL);
        ::usleep(2000000);
        ::send(fd, "t", 1, MSG_NOSIGNAL);
        r = ask(fd, "");  // waits out the recv timeout (2 s) per read until the reply
        if (r.empty()) r = ask(fd, "");
        if (r.empty()) r = ask(fd, "");
        CHECK("slow line refused", r.find("line not finished in time") != std::string::npos);
        CHECK("slow line dropped", closed(fd));
        ::close(fd);

        // A client that sends half a line and vanishes does not stop the others.
        fd = dial(path);
        ::send(fd, "hol", 3, MSG_NOSIGNAL);
        ::close(fd);
        fd = dial(path);
        CHECK("after a torn client", ask(fd, "status\n") == "{\"ok\":true,\"op\":0}\n");
        ::close(fd);
        CHECK("no peer refused (same uid)", s.refused_peers() == 0);
        s.stop();
        CHECK("stop removes the socket", ::lstat(path.c_str(), &st) != 0);
    }
    {
        // A stale socket file (no listener) is replaced.
        int fd = ::socket(AF_UNIX, SOCK_STREAM, 0);
        sockaddr_un a{};
        a.sun_family = AF_UNIX;
        std::snprintf(a.sun_path, sizeof a.sun_path, "%s", path.c_str());
        CHECK("make stale socket", ::bind(fd, reinterpret_cast<sockaddr*>(&a), sizeof a) == 0);
        ::close(fd);
        gale::ctl::Server s;
        std::string err;
        CHECK("stale socket replaced", s.start(path, handler, err));
        int c = dial(path);
        CHECK("serves after replacing", ask(c, "status\n") == "{\"ok\":true,\"op\":0}\n");
        ::close(c);
    }
    {
        // Any other file at the path is left alone and refused.
        const std::string f = dir + "/control_socket_test.file";
        if (FILE* o = std::fopen(f.c_str(), "w")) std::fclose(o);
        gale::ctl::Server s;
        std::string err;
        CHECK("regular file refused", !s.start(f, handler, err) && err.find("not a socket") != std::string::npos);
        struct stat st;
        CHECK("regular file kept", ::stat(f.c_str(), &st) == 0 && S_ISREG(st.st_mode));
        ::unlink(f.c_str());
        CHECK("too long a path refused", !s.start(dir + "/" + std::string(200, 'p'), handler, err));
    }
}

// The scan loop's publish (src/ale_scan.cpp): a try_lock that finds the lock taken
// misses and is retried; at stop, retry_within retries for a bounded time.
static void publish_retry() {
    std::mutex m;
    std::string state = "scan";
    bool dirty = false;
    auto try_publish = [&](const char* s) {  // as ale-scan's try_publish: never waits
        std::unique_lock<std::mutex> lk(m, std::try_to_lock);
        dirty = !lk.owns_lock();
        if (!dirty) state = s;
    };
    std::atomic<bool> held{false}, let_go{false};
    std::thread peer([&] {  // the control thread, holding the lock
        std::lock_guard<std::mutex> lk(m);
        held = true;
        while (!let_go) ::usleep(1000);
    });
    while (!held) ::usleep(1000);
    const double t0 = gale::ctl::mono_s();
    try_publish("wwv");
    CHECK("a busy lock: missed without waiting", dirty && state == "scan" && gale::ctl::mono_s() - t0 < 0.05);
    const double t1 = gale::ctl::mono_s();
    CHECK("retry_within gives up while the lock stays taken",
          !gale::ctl::retry_within(0.05, [&] { try_publish("stopping"); return !dirty; }));
    const double waited = gale::ctl::mono_s() - t1;
    CHECK("retry_within keeps its bound", waited >= 0.05 && waited < 0.5);
    let_go = true;
    peer.join();
    try_publish("wwv");  // the next block's retry
    CHECK("the retry lands once the lock is free", !dirty && state == "wwv");
    // The last publish: the peer takes the lock for 50 ms; the bounded retry outlasts it.
    held = false;
    std::thread peer2([&] {
        std::lock_guard<std::mutex> lk(m);
        held = true;
        ::usleep(50000);
    });
    while (!held) ::usleep(1000);
    try_publish("stopping");
    CHECK("stopping lands after the peer lets go",
          gale::ctl::retry_within(2.0, [&] { if (dirty) try_publish("stopping"); return !dirty; }) && state == "stopping");
    peer2.join();
}

// The cue (src/scan_cue.h): a TO word with the first word of an own address, from a word line as ale-scan
// prints it (MIL-STD-188-141B A.5.2.5.1, A.5.5.3.1, A.5.5.3.2).
static void cue() {
    using gale::cue::Cue;
    const std::string to = R"({"service":"svc-a","world":"svc-a","utc":"x","unix":1700000000.250,"clock":"host",)"
                           R"("khz":7102.000,"window":2,"type":"TO","chars":"TES","word":"000000","fec":0})";
    Cue c;
    CHECK("first word of a long address", gale::cue::first_word("TESTSTA") == "TES");
    CHECK("first word padded", gale::cue::first_word("AB") == "AB@");
    CHECK("TO with an own address's first word", gale::cue::call_to_own(to, {"OTHER1", "TESTSTA"}, c) &&
          c.khz == 7102.0 && c.window == 2 && c.service == "svc-a" && c.chars == "TES" && c.t_unix > 1.7e9);
    CHECK("not ours", !gale::cue::call_to_own(to, {"OTHER1"}, c));
    CHECK("no own address: listen only", !gale::cue::call_to_own(to, {}, c));
    std::string tis = to;
    tis.replace(tis.find("\"TO\""), 4, "\"TIS\"");
    CHECK("TIS is not a call to us", !gale::cue::call_to_own(tis, {"TESTSTA"}, c));
    CHECK("a padded short address", gale::cue::call_to_own(
              R"({"service":"s","unix":5.0,"khz":1.0,"window":1,"type":"TO","chars":"AB@"})", {"AB"}, c));

    gale::cue::Ring r(3, 2.0);
    Cue a; a.t_unix = 100; a.khz = 7102; a.service = "s";
    r.add(a);
    a.t_unix = 101.5; r.add(a);                      // the same call a word later: one cue, its time moved
    uint64_t newest = 0;
    auto got = r.after(0, newest);
    CHECK("one call, one cue", got.size() == 1 && got[0].t_unix == 101.5 && newest == 2 && got[0].seq == 2);
    Cue b = a; b.khz = 14109; b.t_unix = 102; r.add(b);   // another channel: a new cue
    got = r.after(2, newest);
    CHECK("after SEQ: only the new", got.size() == 1 && got[0].khz == 14109 && newest == 3);
    a.t_unix = 200; r.add(a); b.t_unix = 300; r.add(b); a.t_unix = 400; r.add(a);
    got = r.after(0, newest);
    CHECK("the ring keeps its last", got.size() == 3 && got.front().t_unix == 200);

    gale::ctl::Command cmd;
    std::string err;
    CHECK("cues 0", gale::ctl::parse("cues 0", cmd, err) && cmd.op == gale::ctl::Op::Cues && cmd.since == 0);
    CHECK("cues 41", gale::ctl::parse("cues 41", cmd, err) && cmd.since == 41);
    CHECK("cues needs SEQ", !gale::ctl::parse("cues", cmd, err));
    CHECK("cues -1 refused", !gale::ctl::parse("cues -1", cmd, err));
}

// --wwv-defer-mins (src/wwv_defer.h): no block before now + M; a block not yet due keeps its time.
static void wwv_defer() {
    const double now = 1000000, every = 240;  // the amateur plan's interval, minutes
    double last = now - 60, retry = 0;          // a fix a minute old; no counter fix tried yet
    gale::wwv::defer_start(now, 30, every, last, retry);
    CHECK("a recent block keeps its time", last == now - 60);
    CHECK("the counter fix waits 30 min", retry == now + 1800);
    last = now - 300 * 60;                      // a block overdue by an hour
    retry = 0;
    gale::wwv::defer_start(now, 30, every, last, retry);
    CHECK("an overdue block falls due 30 min from the start", now + 1800 - last == every * 60);
    double l2 = 5, r2 = 7;
    gale::wwv::defer_start(now, 0, every, l2, r2);
    CHECK("no defer: nothing moves", l2 == 5 && r2 == 7);
}

int main(int argc, char** argv) {
    std::string dir = argc > 1 ? argv[1] : (std::getenv("TMPDIR") ? std::getenv("TMPDIR") : ".");
    parser();
    cue();
    wwv_defer();
    server(dir);
    publish_retry();
    if (fails) {
        std::printf("control_socket_test: %d failure(s)\n", fails);
        return 1;
    }
    std::printf("control_socket_test: all passed\n");
    return 0;
}
