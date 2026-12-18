// SPDX-License-Identifier: GPL-3.0-or-later
//
// rsp2_record's arguments, refusals and sidecar, apart from the SDRplay API so they run
// off-air (tests/rsp2_record_test.cpp). The device path is src/rsp2_record.cpp.
//
//   parse_args       — the command line, every value checked; nothing touches the device.
//   resolve_model    — the receiver's model (an RSP2, or an RSPdx or RSPdxR2: src/sdr_model.h) fills
//                      the input and LNA left open and checks the ones given; an RSP2 gets the values
//                      parse_args gave it before the RSPdx.
//   offset_clear     — the tuner sits at dial + offset, so the RSP2's DC spur lands there:
//                      both sidebands (dial +- 300..3000 Hz) and the carrier must stay clear.
//   scratch_dir_ok   — the capture goes in a job scratch directory, never under /tmp,
//                      /var/tmp, /dev/shm or the station store.
//   ale_scan_holding — an ale-scan process that drives the RSP2 (not --replay), or another
//                      radio by its --source.
//   sidecar_json     — PREFIX.json beside PREFIX.cs16. Offsets only: no frequency, no serial.

#pragma once

#include <cctype>
#include <cerrno>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <ctime>
#include <dirent.h>
#include <fstream>
#include <iterator>
#include <limits.h>
#include <sstream>
#include <string>
#include <sys/stat.h>
#include <unistd.h>
#include <vector>

#include "sdr_model.h"

namespace gale {
namespace rec {

// Audio passband either side of the carrier that the capture must keep clear of DC.
constexpr double BAND_HI_HZ = 3000.0;
// Clearance between DC and the nearest edge of that band.
constexpr double DC_GUARD_HZ = 2000.0;
// The IF bandwidths, kHz (sdrplay_api_Bw_MHzT: one list for every model).
constexpr int BW_KHZ[] = {200, 300, 600, 1536, 5000, 6000, 7000, 8000};
// The longest capture: a scratch directory is not a store.
constexpr double MAX_SECONDS = 600.0;

struct Args {
    std::string out_dir;          // job scratch directory (must exist)
    std::string name = "capture"; // NAME.cs16 and NAME.json
    double dial_hz = 0;           // never written anywhere
    double offset_hz = 10000.0;   // tuner = dial + offset
    double seconds = 0;
    double rate = 2e6;            // S/s; the receiver runs 2..10 MS/s
    int bw_khz = 200;
    int lna = -1;                 // -1: the model's fixed state at the tuner (resolve_model, sdr::fixed_lna)
    int if_gr_db = 59;            // most IF gain reduction
    char antenna = 0;             // 0: the model's default input (resolve_model): RSP2 H, RSPdx A
    std::string serial;           // empty: the first receiver found; never written anywhere
    bool help = false;
};

inline const char* usage() {
    return "usage: rsp2-record --out-dir DIR --dial-hz HZ --seconds S [options]\n"
           "  Records raw I/Q (CS16) from an SDRplay RSP2 or RSPdx to DIR/NAME.cs16 with DIR/NAME.json beside it.\n"
           "  --out-dir DIR      job scratch directory, existing; never /tmp, /var/tmp, /dev/shm or the store\n"
           "  --name NAME        file name stem (default capture)\n"
           "  --dial-hz HZ       the radio's dial; never written to the sidecar or printed\n"
           "  --offset-hz HZ     tuner = dial + HZ (default 10000; |HZ| >= 5000 keeps dial+-300..3000 off DC)\n"
           "  --seconds S        capture length (at most 600)\n"
           "  --rate HZ          I/Q rate, 2e6..10e6 (default 2e6)\n"
           "  --bw-khz K         IF bandwidth: 200 300 600 1536 5000 6000 7000 8000 (default 200)\n"
           "  --lna N            LNA state (default: RSP2 4 on H, 8 on A/B, its most attenuation;\n"
           "                     RSPdx the RSP2's 37 dB on HF: 10 below 12 MHz, 11 from 12 to 60 MHz)\n"
           "  --ifgr DB          IF gain reduction, 20..59 dB (default 59)\n"
           "  --antenna X        input: RSP2 H|A|B (default H); RSPdx A|B|C (default A)\n"
           "  --serial S         this receiver only (default: the first found)\n"
           "Refuses (exit 2) unless sdrplay.service is active and no ale-scan process holds the receiver,\n"
           "and when the input or the LNA state is not the receiver's.\n"
           "Exit 0: capture complete. 1: the device failed or the capture was cut short (the files are kept).\n";
}

inline bool parse_double(const char* s, double& v) {
    if (!s || !*s) return false;
    char* end = nullptr;
    errno = 0;
    v = std::strtod(s, &end);
    return errno == 0 && end && *end == '\0' && std::isfinite(v);
}

inline bool parse_int(const char* s, int& v) {
    double d;
    if (!parse_double(s, d) || d != std::floor(d) || d < INT_MIN || d > INT_MAX) return false;
    v = static_cast<int>(d);
    return true;
}

inline bool name_ok(const std::string& n) {
    if (n.empty() || n.size() > 100 || n[0] == '.') return false;
    for (char c : n)
        if (!(std::isalnum(static_cast<unsigned char>(c)) || c == '.' || c == '_' || c == '-')) return false;
    return true;
}

// The tuner offset keeps DC off the carrier and both sidebands: |offset| >= 3000 + 2000 Hz.
// The far sideband edge must also sit inside the IF filter and the sampled span.
inline bool offset_clear(double offset_hz, double rate, int bw_khz, std::string& err) {
    const double a = std::fabs(offset_hz);
    if (a < BAND_HI_HZ + DC_GUARD_HZ) {
        err = "--offset-hz must be at least " + std::to_string(static_cast<int>(BAND_HI_HZ + DC_GUARD_HZ)) +
              " Hz from 0: the RSP2's DC spur would sit on dial+-300..3000 Hz or the carrier";
        return false;
    }
    const double far = a + BAND_HI_HZ;
    if (far > 0.4 * bw_khz * 1e3 || far > 0.4 * rate) {
        err = "--offset-hz too large: dial+-3000 Hz would fall outside the IF filter or the sampled span";
        return false;
    }
    return true;
}

// Returns false with err set. Every value is checked before anything opens the device.
inline bool parse_args(int argc, const char* const* argv, Args& a, std::string& err) {
    bool have_out = false, have_dial = false, have_secs = false;
    for (int i = 1; i < argc; ++i) {
        const std::string k = argv[i];
        if (k == "-h" || k == "--help") { a.help = true; return true; }
        if (k.rfind("--", 0) != 0) { err = "unexpected argument: " + k; return false; }
        if (i + 1 >= argc) { err = k + " needs a value"; return false; }
        const char* v = argv[++i];
        bool ok = true;
        if (k == "--out-dir") { a.out_dir = v; have_out = true; ok = !a.out_dir.empty(); }
        else if (k == "--name") { a.name = v; ok = name_ok(a.name); }
        else if (k == "--dial-hz") { ok = parse_double(v, a.dial_hz) && a.dial_hz >= 1e4 && a.dial_hz <= 2e9; have_dial = true; }
        else if (k == "--offset-hz") ok = parse_double(v, a.offset_hz);
        else if (k == "--seconds") { ok = parse_double(v, a.seconds) && a.seconds > 0 && a.seconds <= MAX_SECONDS; have_secs = true; }
        else if (k == "--rate") ok = parse_double(v, a.rate) && a.rate >= 2e6 && a.rate <= 10e6;
        else if (k == "--bw-khz") {
            ok = parse_int(v, a.bw_khz);
            bool known = false;
            for (int b : BW_KHZ) known = known || b == a.bw_khz;
            ok = ok && known;
        }
        else if (k == "--lna") ok = parse_int(v, a.lna) && a.lna >= 0;
        else if (k == "--ifgr") ok = parse_int(v, a.if_gr_db) && a.if_gr_db >= 20 && a.if_gr_db <= 59;
        else if (k == "--antenna") {
            ok = std::strlen(v) == 1 && (v[0] == 'H' || v[0] == 'A' || v[0] == 'B' || v[0] == 'C');
            a.antenna = v[0];
        }
        else if (k == "--serial") { a.serial = v; ok = !a.serial.empty(); }
        else { err = "unknown option: " + k; return false; }
        if (!ok) {
            // The dial is never echoed back.
            err = "bad value for " + k + (k == "--dial-hz" || k == "--serial" ? std::string() : ": " + std::string(v));
            return false;
        }
    }
    if (!have_out) { err = "--out-dir is required"; return false; }
    if (!have_dial) { err = "--dial-hz is required"; return false; }
    if (!have_secs) { err = "--seconds is required"; return false; }
    if (a.bw_khz * 1e3 > a.rate) { err = "--bw-khz wider than --rate"; return false; }
    return offset_clear(a.offset_hz, a.rate, a.bw_khz, err);
}

// The input and the LNA state on the receiver found: the model's default input when none was given,
// and its fixed state at the tuner (dial + offset, sdr::fixed_lna) when no --lna was. Refuses an input
// the model does not have and a state above its range there. An RSP2 gets what parse_args gave it
// before the RSPdx: H, and 4 on H or 8 on A or B. An RSPdx gets the state with the gain reduction
// closest to the RSP2's there (37 dB on HF: state 10 below 12 MHz, 11 from 12 to 60 MHz).
inline bool resolve_model(Args& a, sdr::Model m, std::string& err) {
    if (m == sdr::Model::None) { err = "no RSP2 found"; return false; }
    if (!a.antenna) a.antenna = sdr::default_antenna(m);
    if (!sdr::antenna_ok(m, a.antenna)) {
        err = std::string("--antenna ") + a.antenna + " is not an input of the " + sdr::model_name(m) + " (" +
              sdr::antennas(m) + ")";
        return false;
    }
    const int lna_max = sdr::lna_max(m, a.antenna, a.dial_hz + a.offset_hz);
    if (a.lna < 0) a.lna = sdr::fixed_lna(m, a.antenna, a.dial_hz + a.offset_hz);
    if (a.lna > lna_max) { err = "--lna above " + std::to_string(lna_max) + " on antenna " + a.antenna; return false; }
    return true;
}

// True when path is root or lies under it (both canonical).
inline bool under(const std::string& path, const std::string& root) {
    if (root.empty()) return false;
    std::string r = root;
    while (r.size() > 1 && r.back() == '/') r.pop_back();
    return path == r || (path.size() > r.size() && path.compare(0, r.size(), r) == 0 && path[r.size()] == '/');
}

inline std::vector<std::string> forbidden_roots() {
    return {"/tmp", "/var/tmp", "/dev/shm", "/srv/greybeard-store"};
}

// The scratch directory, canonical in real; refused under any forbidden root (each root is
// canonicalised too, so a symlinked /tmp is still /tmp).
inline bool scratch_dir_ok(const std::string& dir, const std::vector<std::string>& forbidden, std::string& real,
                           std::string& err) {
    char buf[PATH_MAX];
    if (!realpath(dir.c_str(), buf)) { err = "--out-dir " + dir + ": " + std::strerror(errno); return false; }
    real = buf;
    struct stat st;
    if (stat(buf, &st) != 0 || !S_ISDIR(st.st_mode)) { err = "--out-dir " + dir + " is not a directory"; return false; }
    for (const auto& f : forbidden) {
        char fb[PATH_MAX];
        const std::string froot = realpath(f.c_str(), fb) ? std::string(fb) : f;
        if (under(real, froot) || under(real, f)) {
            err = "--out-dir " + dir + " is under " + f + ": captures go in the job's scratch, never there";
            return false;
        }
    }
    if (access(buf, W_OK | X_OK) != 0) { err = "--out-dir " + dir + " is not writable"; return false; }
    return true;
}

// The pid of an ale-scan process that drives the radio `source` (one without --replay, whose
// --source is that one; no --source is rsp2), or 0.
// proc_root: /proc, or a directory laid out like it (tests).
inline long ale_scan_holding(const std::string& proc_root, const std::string& source = "rsp2") {
    DIR* d = opendir(proc_root.c_str());
    if (!d) return 0;
    long found = 0;
    while (dirent* e = readdir(d)) {
        char* end = nullptr;
        const long pid = std::strtol(e->d_name, &end, 10);
        if (pid <= 0 || !end || *end) continue;
        const std::string base = proc_root + "/" + e->d_name;
        std::ifstream c(base + "/cmdline", std::ios::binary);
        std::string raw((std::istreambuf_iterator<char>(c)), std::istreambuf_iterator<char>());
        std::vector<std::string> argv;
        std::string cur;
        for (char ch : raw) {
            if (ch == '\0') { argv.push_back(cur); cur.clear(); }
            else cur += ch;
        }
        if (!cur.empty()) argv.push_back(cur);
        std::string prog;
        if (!argv.empty()) {
            prog = argv[0];
            const auto s = prog.rfind('/');
            if (s != std::string::npos) prog = prog.substr(s + 1);
        } else {
            // No command line to read: go by its name, and count it as holding.
            std::ifstream cm(base + "/comm");
            std::getline(cm, prog);
        }
        if (prog != "ale-scan") continue;
        bool replay = false;
        std::string src = "rsp2";
        for (size_t i = 1; i < argv.size(); ++i) {
            replay = replay || argv[i] == "--replay";
            if (argv[i] == "--source" && i + 1 < argv.size()) src = argv[i + 1];
        }
        // No command line (only its name): it may hold either radio.
        if (!replay && (src == source || argv.empty())) { found = pid; break; }
    }
    closedir(d);
    return found;
}

inline std::string iso_utc(double unix_s) {
    if (!(unix_s > 0)) return "";
    const time_t whole = static_cast<time_t>(std::floor(unix_s));
    long us = std::lround((unix_s - static_cast<double>(whole)) * 1e6);
    time_t w = whole;
    if (us >= 1000000) { us -= 1000000; ++w; }
    tm t;
    gmtime_r(&w, &t);
    char b[64];
    std::snprintf(b, sizeof b, "%04d-%02d-%02dT%02d:%02d:%02d.%06ldZ", t.tm_year + 1900, t.tm_mon + 1, t.tm_mday,
                  t.tm_hour, t.tm_min, t.tm_sec, us);
    return b;
}

inline std::string json_str(const std::string& s) {
    std::string o = "\"";
    for (unsigned char c : s) {
        if (c == '"' || c == '\\') { o += '\\'; o += static_cast<char>(c); }
        else if (c < 0x20) { char b[8]; std::snprintf(b, sizeof b, "\\u%04x", c); o += b; }
        else o += static_cast<char>(c);
    }
    return o + "\"";
}

struct Meta {
    double start_unix = 0;     // UTC of the first sample written (the source's timeline)
    double rate = 0;
    double offset_hz = 0;      // tuner minus dial
    int bw_khz = 0;
    int lna = 0, if_gr_db = 0;
    char antenna = 'H';
    uint64_t samples = 0;      // in the file, fill included
    double requested_s = 0;
    uint64_t lost = 0;         // zero fill for samples the radio lost (in the file)
    uint64_t unsized_gaps = 0; // breaks whose loss could not be sized (not filled)
    unsigned overloads = 0;
    bool complete = false;     // false: still recording, or cut short
    std::string reason;        // why it ended short (empty when complete)
};

inline std::string num(double v) {
    char b[64];
    std::snprintf(b, sizeof b, "%.17g", v);
    return b;
}

// PREFIX.json. `rate` is the key tools/iq_floor.py reads; `centre_offset_hz` is the tuner
// relative to the dial (tools/iq_leak.py). No frequency, no serial.
inline std::string sidecar_json(const Meta& m) {
    std::ostringstream o;
    o << "{\n"
      << " \"tool\": \"rsp2_record\",\n"
      << " \"format\": \"cs16\",\n"
      << " \"start_utc\": " << json_str(iso_utc(m.start_unix)) << ",\n"
      << " \"start_unix\": " << num(m.start_unix) << ",\n"
      << " \"rate\": " << num(m.rate) << ",\n"
      << " \"centre_offset_hz\": " << num(m.offset_hz) << ",\n"
      << " \"bw_khz\": " << m.bw_khz << ",\n"
      << " \"gain\": {\"lna_state\": " << m.lna << ", \"if_gr_db\": " << m.if_gr_db
      << ", \"antenna\": \"" << m.antenna << "\", \"agc\": false},\n"
      << " \"samples\": " << m.samples << ",\n"
      << " \"seconds\": " << num(m.rate > 0 ? static_cast<double>(m.samples) / m.rate : 0) << ",\n"
      << " \"requested_seconds\": " << num(m.requested_s) << ",\n"
      << " \"lost_samples\": " << m.lost << ",\n"
      << " \"unsized_gaps\": " << m.unsized_gaps << ",\n"
      << " \"overloads\": " << m.overloads << ",\n"
      << " \"complete\": " << (m.complete ? "true" : "false") << ",\n"
      << " \"reason\": " << json_str(m.reason) << "\n"
      << "}\n";
    return o.str();
}

// Write text to path atomically (tmp + rename in the same directory).
inline bool write_atomic(const std::string& path, const std::string& s, std::string& err) {
    const std::string tmp = path + ".part";
    FILE* f = std::fopen(tmp.c_str(), "w");
    if (!f) { err = tmp + ": " + std::strerror(errno); return false; }
    const bool ok = std::fwrite(s.data(), 1, s.size(), f) == s.size() && std::fflush(f) == 0 && fsync(fileno(f)) == 0;
    std::fclose(f);
    if (!ok || std::rename(tmp.c_str(), path.c_str()) != 0) { err = path + ": write failed"; return false; }
    return true;
}

// Write the sidecar atomically.
inline bool write_sidecar(const std::string& path, const Meta& m, std::string& err) {
    return write_atomic(path, sidecar_json(m), err);
}

}  // namespace rec
}  // namespace gale
