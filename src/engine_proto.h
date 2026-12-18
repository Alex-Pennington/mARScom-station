// SPDX-License-Identifier: GPL-3.0-or-later
//
// Wire protocol between ale-scan (front end, at the radio) and ale-engine (decoder,
// on a bigger machine). One TCP connection, frames in order, little-endian:
//
//   frame = u32 magic "GALF", u32 type, u32 payload length, payload
//
// front end -> engine
//   HELLO  u32 version, u32 max_fec, u32 n, f64 offsets[n]
//   VISIT  u32 visit, u32 window(1-based), f64 rate, f64 visit_t0, u8 gap,
//          u8 clock_valid, f64 clock_offset_s, f64 clock_sigma_ms, f64 clock_t_unix,
//          u32 n_ch, n_ch x { f64 dial_hz, u32 decim, f64 delay_in }
//          [u8 resume, u64 base]  (FEAT_RESUME) resume 1: the visit goes back to the
//          engine after a link loss, and its audio here starts at audio sample base of
//          the visit (visit_t0 is that sample's time)
//   AUDIO  u32 visit, u32 n (samples per channel), u8 flags, n_ch x n int16 (channel-major)
//          flags: AUDIO_GAP the visit had a timeline restart; AUDIO_BACKFILL (FEAT_RESUME)
//          audio the engine missed during a link loss, for its captures only: not decoded
//   LOSS   u32 visit, u32 n (audio samples per channel), u8 kind  (FEAT_LOSS)
//          kind LOSS_SKIPPED: n samples here were lost and are not sent (the timeline
//          moves on by n); LOSS_IN_NEXT: n samples of the next AUDIO frame are zero fill
//          for lost ones
//   END    u32 visit
//   STATUS JSON text: the front end's own state (window, peak, overloads, gain, clock)
//   RECORD u32 visit, u32 n, n x { u32 channel index, u8 label length, label bytes }:
//          record those channels for the whole visit (scheduled nets)
//   FILE   (FEAT_FILES) a verdict job: a closed capture's WAV or sidecar for the engine's
//          capture hook (layout below, kind FILE_JOB)
//   FILE_ACK (FEAT_FILES) a returned file is in the station's store (layout below)
// engine -> front end
//   ACK    u32 visit, u64 samples done (per channel), i64 last activity sample (-1: none),
//          [u32 features] (FEAT_* bits; an engine without them sends none). Samples count
//          from the start of the visit's audio on this connection, backfill and losses
//          included.
//   WORD   JSON text of one decoded word
//   FILE   (FEAT_FILES) a result going back to the station: a capture, its sidecar, its
//          verdict and payloads (kind FILE_RESULT); a capture's last file is STEM.done
//   FILE_ACK (FEAT_FILES) a verdict job's file is in hand
//
// FILE: u8 kind, u16 name length, name, u64 total bytes, u64 offset, u8 last,
//       [64 hex chars of the file's sha256 when last], bytes. A file goes in order, in
//       chunks of at most FILE_CHUNK bytes; a name is a plain file name (no '/', not
//       starting with '.').
// FILE_ACK: u8 kind, u16 name length, name, u8 ok. ok 0: the receiver could not keep it
//       (or its size or sha256 did not match); the sender sends it again later. The sender
//       deletes its copy only after ok 1.
// HELLO may carry, after the offsets, u32 front-end features (FEAT_FILES: it takes FILE
// frames). An engine without it ignores the extra bytes.
//
// Each channel is 8 kHz real audio, 16 kB/s: the raw I/Q never leaves the radio host.

#pragma once

#include <arpa/inet.h>
#include <cerrno>
#include <cstdint>
#include <cstring>
#include <netdb.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <string>
#include <sys/socket.h>
#include <unistd.h>
#include <vector>

namespace gale {
namespace proto {

constexpr uint32_t MAGIC = 0x464C4147;  // "GALF"
constexpr uint32_t VERSION = 1;
enum Type : uint32_t { HELLO = 1, VISIT = 2, AUDIO = 3, END = 4, STATUS = 5, RECORD = 6, LOSS = 7, ACK = 10, WORD = 11,
                       FILE = 12, FILE_ACK = 13 };
// What an engine understands beyond VERSION 1, in its ACKs. A front end sends LOSS frames,
// the VISIT resume fields and backfill only to an engine that said so: an older engine
// drops the connection on a frame type it does not know.
enum Feature : uint32_t { FEAT_LOSS = 1, FEAT_RESUME = 2, FEAT_FILES = 4 };
enum FileKind : uint8_t { FILE_RESULT = 0, FILE_JOB = 1, FILE_VERDICT = 2 };
// FILE_RESULT: a capture of the engine's own; FILE_VERDICT: what a verdict job made, for the
// front end's own capture of that name.
// An ACK with this many samples: the engine refuses the visit's frames (they cannot be
// decoded); the connection closes after it.
constexpr uint64_t ACK_REFUSED = UINT64_MAX - 1;
constexpr size_t FILE_CHUNK = 256 * 1024;

// A plain file name: what FILE frames may carry.
inline bool plain_name(const std::string& n) {
    if (n.empty() || n.size() > 240 || n[0] == '.') return false;
    for (char c : n)
        if (c == '/' || c == '\0' || c == '\n') return false;
    return true;
}
enum AudioFlag : uint8_t { AUDIO_GAP = 1, AUDIO_BACKFILL = 4 };
enum LossKind : uint8_t { LOSS_SKIPPED = 0, LOSS_IN_NEXT = 1 };

// Byte buffer writer/reader (host is little-endian x86).
struct Out {
    std::vector<uint8_t> b;
    template <class T> void put(T v) {
        const uint8_t* p = reinterpret_cast<const uint8_t*>(&v);
        b.insert(b.end(), p, p + sizeof(T));
    }
    void bytes(const void* p, size_t n) {
        const uint8_t* q = static_cast<const uint8_t*>(p);
        b.insert(b.end(), q, q + n);
    }
};
struct In {
    const uint8_t* p;
    size_t left;
    bool ok = true;
    template <class T> T get() {
        T v{};
        if (left < sizeof(T)) { ok = false; return v; }
        std::memcpy(&v, p, sizeof(T));
        p += sizeof(T);
        left -= sizeof(T);
        return v;
    }
};

inline bool write_all(int fd, const void* p, size_t n) {
    const char* c = static_cast<const char*>(p);
    while (n) {
        ssize_t w = ::send(fd, c, n, MSG_NOSIGNAL);
        if (w < 0) { if (errno == EINTR) continue; return false; }
        c += w;
        n -= static_cast<size_t>(w);
    }
    return true;
}
inline bool read_all(int fd, void* p, size_t n) {
    char* c = static_cast<char*>(p);
    while (n) {
        ssize_t r = ::recv(fd, c, n, 0);
        if (r == 0) return false;
        if (r < 0) { if (errno == EINTR) continue; return false; }
        c += r;
        n -= static_cast<size_t>(r);
    }
    return true;
}

inline bool send_frame(int fd, uint32_t type, const std::vector<uint8_t>& payload) {
    uint32_t h[3] = {MAGIC, type, static_cast<uint32_t>(payload.size())};
    return write_all(fd, h, sizeof h) && (payload.empty() || write_all(fd, payload.data(), payload.size()));
}
inline bool recv_frame(int fd, uint32_t& type, std::vector<uint8_t>& payload) {
    uint32_t h[3];
    if (!read_all(fd, h, sizeof h) || h[0] != MAGIC || h[2] > (64u << 20)) return false;
    type = h[1];
    payload.resize(h[2]);
    return h[2] == 0 || read_all(fd, payload.data(), h[2]);
}

// "host:port" -> connected socket, or -1.
inline int connect_tcp(const std::string& hostport, std::string& err) {
    auto c = hostport.rfind(':');
    if (c == std::string::npos) { err = "need host:port"; return -1; }
    std::string host = hostport.substr(0, c), port = hostport.substr(c + 1);
    addrinfo hints{}, *res = nullptr;
    hints.ai_socktype = SOCK_STREAM;
    int rc = getaddrinfo(host.c_str(), port.c_str(), &hints, &res);
    if (rc) { err = gai_strerror(rc); return -1; }
    int fd = -1;
    for (addrinfo* a = res; a; a = a->ai_next) {
        fd = ::socket(a->ai_family, a->ai_socktype | SOCK_CLOEXEC, a->ai_protocol);
        if (fd < 0) continue;
        if (::connect(fd, a->ai_addr, a->ai_addrlen) == 0) break;
        ::close(fd);
        fd = -1;
    }
    freeaddrinfo(res);
    if (fd < 0) { err = std::string("connect ") + hostport + ": " + std::strerror(errno); return -1; }
    int one = 1;
    setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof one);
    return fd;
}

// Listening socket on "host:port" (host may be 127.0.0.1), or -1.
inline int listen_tcp(const std::string& hostport, std::string& err) {
    auto c = hostport.rfind(':');
    if (c == std::string::npos) { err = "need host:port"; return -1; }
    std::string host = hostport.substr(0, c), port = hostport.substr(c + 1);
    addrinfo hints{}, *res = nullptr;
    hints.ai_socktype = SOCK_STREAM;
    hints.ai_flags = AI_PASSIVE;
    int rc = getaddrinfo(host.c_str(), port.c_str(), &hints, &res);
    if (rc) { err = gai_strerror(rc); return -1; }
    int fd = ::socket(res->ai_family, res->ai_socktype | SOCK_CLOEXEC, res->ai_protocol);  // no child holds the port
    int one = 1;
    setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &one, sizeof one);
    if (fd < 0 || ::bind(fd, res->ai_addr, res->ai_addrlen) || ::listen(fd, 1)) {
        err = std::string("listen ") + hostport + ": " + std::strerror(errno);
        freeaddrinfo(res);
        if (fd >= 0) ::close(fd);
        return -1;
    }
    freeaddrinfo(res);
    return fd;
}

}  // namespace proto
}  // namespace gale
