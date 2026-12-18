// SPDX-License-Identifier: GPL-3.0-or-later
//
// rsp2-record: raw I/Q from the station's SDRplay receiver (an RSP2, or an RSPdx or RSPdxR2:
// src/sdr_model.h) into a job scratch directory, for the engineering kiosk's dummy-load leakage
// captures (tools/iq_leak.py reads them).
//
//   rsp2-record --out-dir DIR --dial-hz HZ --seconds S [--offset-hz HZ] [...]
//
// DIR/NAME.cs16 is interleaved int16 I, Q at --rate, the tuner at dial + --offset-hz (zero IF,
// AGC off, fixed gain). DIR/NAME.json is written before the first sample (complete: false)
// and again at the end, so a capture cut short is kept and says so. Sample loss is zero
// filled in the file, so a sample's index is its time; the sidecar counts the fill.
//
// It refuses (exit 2) before opening the device unless sdrplay.service is active and no
// ale-scan process drives the receiver, and, once the API has said which model is there, when the
// input or the LNA state is not that model's. It keys nothing and writes nothing outside DIR.
// Arguments, refusals and the sidecar: src/rsp2_record.h.

#include "rsp2_record.h"

#include <algorithm>
#include <csignal>
#include <fcntl.h>
#include <spawn.h>
#include <sys/statvfs.h>
#include <sys/wait.h>

#ifdef GALE_HAVE_SDRPLAY
#include "iq_source.h"
#endif

extern char** environ;

namespace {

volatile std::sig_atomic_t g_stop = 0;
void on_signal(int) { g_stop = 1; }

bool service_active(const char* unit) {
    const char* argv[] = {"systemctl", "is-active", "--quiet", unit, nullptr};
    pid_t pid;
    if (posix_spawnp(&pid, "systemctl", nullptr, nullptr, const_cast<char* const*>(argv), environ) != 0) return false;
    int st = 0;
    if (waitpid(pid, &st, 0) != pid) return false;
    return WIFEXITED(st) && WEXITSTATUS(st) == 0;
}

int refuse(const std::string& why) {
    std::fprintf(stderr, "rsp2-record: refused: %s\n", why.c_str());
    return 2;
}

}  // namespace

int main(int argc, char** argv) {
    using namespace gale::rec;
    Args a;
    std::string err;
    if (!parse_args(argc, argv, a, err)) {
        std::fprintf(stderr, "rsp2-record: %s\n%s", err.c_str(), usage());
        return 2;
    }
    if (a.help) {
        std::fputs(usage(), stdout);
        return 0;
    }
    std::string dir;
    if (!scratch_dir_ok(a.out_dir, forbidden_roots(), dir, err)) return refuse(err);
    const std::string iq_path = dir + "/" + a.name + ".cs16";
    const std::string side_path = dir + "/" + a.name + ".json";
    struct stat st;
    if (stat(iq_path.c_str(), &st) == 0 || stat(side_path.c_str(), &st) == 0)
        return refuse(a.name + ".cs16 or " + a.name + ".json is already in " + dir + ": never overwritten");
    const double bytes = a.rate * a.seconds * 4.0;
    struct statvfs vf;
    if (statvfs(dir.c_str(), &vf) == 0 && static_cast<double>(vf.f_bavail) * vf.f_frsize < 2.0 * bytes)
        return refuse("not enough free space in " + dir + " for twice the capture");

    if (!service_active("sdrplay.service")) return refuse("sdrplay.service is not active");
    if (const long pid = ale_scan_holding("/proc"))
        return refuse("ale-scan (pid " + std::to_string(pid) + ") holds the receiver");

#ifndef GALE_HAVE_SDRPLAY
    return refuse("this build has no SDRplay API (rebuild where /usr/local has sdrplay_api.h)");
#else
    // The model fills the input and LNA left open (an RSP2: H, and 4 on H or 8 on A/B, as always).
    {
        const gale::sdr::Model model = gale::sdrplay_probe(a.serial, err);
        if (model == gale::sdr::Model::None) {
            std::fprintf(stderr, "rsp2-record: device: %s\n", err.c_str());
            return 1;
        }
        if (!resolve_model(a, model, err)) return refuse(err);
        std::fprintf(stderr, "rsp2-record: %s, antenna %c\n", gale::sdr::model_name(model), a.antenna);
    }

    std::signal(SIGINT, on_signal);
    std::signal(SIGTERM, on_signal);
    std::signal(SIGHUP, on_signal);

    const int fd = open(iq_path.c_str(), O_WRONLY | O_CREAT | O_EXCL | O_CLOEXEC, 0600);
    if (fd < 0) return refuse(iq_path + ": " + std::strerror(errno));
    FILE* out = fdopen(fd, "wb");

    Meta m;
    m.rate = a.rate;
    m.offset_hz = a.offset_hz;
    m.bw_khz = a.bw_khz;
    m.lna = a.lna;
    m.if_gr_db = a.if_gr_db;
    m.antenna = a.antenna;
    m.requested_s = a.seconds;
    m.reason = "recording";
    if (!write_sidecar(side_path, m, err)) {
        std::fprintf(stderr, "rsp2-record: %s\n", err.c_str());
        std::fclose(out);
        return 1;
    }

    gale::Rsp2Options ro;
    ro.serial = a.serial;
    ro.lna_state = ro.lna_high = ro.lna_low = a.lna;  // one fixed gain on every band
    ro.if_gr_db = a.if_gr_db;
    ro.antenna = a.antenna;
    auto src = gale::make_rsp2_source(ro);
    int rc = 0;
    bool first = true;
    uint64_t first_num = 0;
    const uint64_t want = static_cast<uint64_t>(std::llround(a.seconds * a.rate));
    if (!src->open(a.rate, a.bw_khz, err) || !src->tune(a.dial_hz + a.offset_hz, err, 0)) {
        m.reason = "device: " + err;
        rc = 1;
    } else {
        std::fprintf(stderr, "rsp2-record: recording %.1f s at %.0f S/s, offset %+.0f Hz, LNA %d, IF GR %d dB\n",
                     a.seconds, a.rate, a.offset_hz, a.lna, a.if_gr_db);
        gale::IqBlock b;
        const size_t chunk = static_cast<size_t>(a.rate / 50);
        while (m.samples < want) {
            if (g_stop) { m.reason = "stopped by signal"; rc = 1; break; }
            const size_t n = static_cast<size_t>(std::min<uint64_t>(chunk, want - m.samples));
            if (!src->read(b, n)) { m.reason = "device: stream stalled or removed"; rc = 1; break; }
            const size_t got = b.iq.size() / 2;
            if (!got) continue;
            if (first) {
                first = false;
                first_num = b.num;
                m.start_unix = b.unix_first;
            } else if (b.gap_before) {
                ++m.unsized_gaps;
            }
            m.lost += b.filled;
            if (std::fwrite(b.iq.data(), 4, got, out) != got) { m.reason = "write failed"; rc = 1; break; }
            m.samples += got;
        }
        // The source's timeline improves as blocks arrive: the first sample's time, now.
        double t;
        if (!first && src->time_of(first_num, t)) m.start_unix = t;
        m.overloads = src->overloads();
    }
    src->close();
    if (std::fflush(out) != 0 || fsync(fileno(out)) != 0) { m.reason = "write failed"; rc = 1; }
    std::fclose(out);
    m.complete = rc == 0;
    if (m.complete) m.reason.clear();
    if (!write_sidecar(side_path, m, err)) {
        std::fprintf(stderr, "rsp2-record: %s\n", err.c_str());
        rc = 1;
    }
    std::fprintf(stderr, "rsp2-record: %s: %llu samples, %llu lost (filled), %llu unsized gaps, %u overloads%s%s\n",
                 m.complete ? "complete" : "cut short", static_cast<unsigned long long>(m.samples),
                 static_cast<unsigned long long>(m.lost), static_cast<unsigned long long>(m.unsized_gaps),
                 m.overloads, m.reason.empty() ? "" : ": ", m.reason.c_str());
    return rc;
#endif
}
