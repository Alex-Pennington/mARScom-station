// SPDX-License-Identifier: GPL-3.0-or-later
//
// ale-scan — scan a channel matrix with one wideband receiver.
//
// A plan (tools/qrg_plan.py, from a .qrg scan group, or tools/merge_plan.py) lists tuning
// windows, each with the ALE channels that fit in it. ale-scan tunes the RSP2 to
// each window in turn, cuts out every channel of that window, decodes them all at
// the same time for the dwell, and moves on. A window with traffic is held until
// it goes quiet. With a "wwv" line in the plan and --wwv-live, it also spends a
// block of time on WWV now and then, feeding phoenix-wwv's wwv_live for clock sync.
//
// Decoding runs here, or with --engine HOST:PORT on an ale-engine elsewhere (a
// bigger machine): only 8 kHz channel audio crosses the network. If the engine
// cannot be reached or the link breaks, ale-scan decodes locally and tries the engine
// again (5 s doubling to 60 s); once it answers, the visit in hand goes back to it.
//
// SIGTERM, SIGINT or SIGHUP (a service stop or restart) ends the scan as --stop-at does
// (SIGHUP only without --own, whose identity file it then reloads instead):
// the visit in hand ends, and ale-scan waits for the engine to finish it before exiting,
// so a loaded engine that trails by tens of seconds still gets, decodes and records every
// sample sent (at most STOP_DRAIN_S; a second signal ends it at once). Exiting at once
// lost that backlog: the closed socket reset the connection under the engine's queue.
//
// Output: one JSON line per decoded word on stdout.

#include "Codec/ale_decoder.h"
#include "cat_audio_source.h"
#include "channelizer.h"
#include "control_socket.h"
#include "scan_cue.h"
#include "wwv_defer.h"
#include "decode_route.h"
#include "engine_proto.h"
#include "iq_source.h"
#include "pool.h"
#include "replay_live.h"
#include "rtlsdr_source.h"
#include "scan_common.h"

#include <atomic>
#include <cctype>
#include <climits>
#include <chrono>
#include <cinttypes>
#include <condition_variable>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <deque>
#include <fstream>
#include <algorithm>
#include <functional>
#include <iterator>
#include <map>
#include <set>
#include <memory>
#include <mutex>
#include <poll.h>
#include <csignal>
#include <sstream>
#include <string>
#include <thread>
#include <vector>
#include <sys/stat.h>
#include <unistd.h>

using gale::ClockFix;
using gale::now_unix;

namespace {

void usage() {
    std::fprintf(stderr,
        "usage: ale-scan --plan FILE [options]\n"
        "  --lag-file PATH      publish scanner decode backlog for gale-rx\n"
        "  --source rsp2|rtlsdr|cat-audio  the radio (default rsp2); --replay overrides rsp2 and rtlsdr with test files\n"
        "rsp2 (the default source: an SDRplay RSP2, RSPdx or RSPdxR2; defaults RSP2 / RSPdx):\n"
        "  --serial SN          the receiver's serial (default: the first found)\n"
        "  --lna N              LNA state 9-18 MHz (default 2 / 4)\n"
        "  --lna-low N          LNA state below 9 MHz (default 4 / 10)\n"
        "  --lna-high N         LNA state at 18 MHz and up (default 1 / 2)\n"
        "  --ifgr DB            IF gain reduction, dB (default 59)\n"
        "  --antenna X          input: RSP2 H|A|B (default H, Hi-Z: the fan dipole via its balun);\n"
        "                       RSPdx A|B|C (default A)\n"
        "rtlsdr (--source rtlsdr; a plan at 225001..300000 or 900001..2400000 S/s, bw_khz no wider):\n"
        "  --rtl-index N        device index (default 0)\n"
        "  --rtl-gain DB        tuner gain, dB, nearest the tuner has (default its middle step)\n"
        "  --rtl-direct auto|0|1|2  direct sampling: 0 off (the V4's own HF path), 2 Q branch (a V3),\n"
        "                       1 I branch; auto by the tuner: R828D 0, R820T 2 (default auto)\n"
        "  --rtl-ppm N          crystal correction, ppm (default 0)\n"
        "cat-audio (--source cat-audio; issue #172 route (b), a test path: ale-scan becomes a second CAT writer,\n"
        "  docs/cat-hamlib.md): a receiver's 48 kHz audio from an ALSA card, tuned by CAT through a helper. The\n"
        "  plan must say \"receiver audio\" (tools/qrg_plan.py --audio-receiver): one channel a window, centre = dial.\n"
        "  Each visit hears Td - (CAT + settle) of audio, Td = 1 / the plan's scan_rate (else its dwell); a visit\n"
        "  under one word (Trw 392 ms) is heard to its end and counted short. Refused at start (exit 2) when the\n"
        "  data file's CAT p95 and settle leave under one word in Td, or are not measured.\n"
        "  A visit is held past its listen only by ALE activity: MIL-STD-188-141B A.5.5.3.2 has a scanner that\n"
        "  detects ALE signaling attempt to achieve word sync. A detection without word sync (the tone detector,\n"
        "  or a candidate that failed FEC) holds it at most 2 Trw past the detection, our own reading of what\n"
        "  that attempt needs (the most time a whole word takes to arrive from any phase); word sync or a\n"
        "  decoded word holds it by --hold-secs. One line a minute, with its UTC time: visits, the visit\n"
        "  interval p50 and max, the visits held, and the words.\n"
        "  The audio ending ends the scan (issue #177): arecord exiting, its pipe at EOF, or no audio for 3 s.\n"
        "  One line starting ERROR, its UTC time and the cause, then exit 1; a tune without audio is no visit.\n"
        "  --audio-device DEV   the ALSA capture device (arecord -D)\n"
        "  --cat-port PATH      the radio's CAT port\n"
        "  --data-file FILE     the radio's data file (plans/radios/*.json)\n"
        "  --cat-helper PATH    tools/radio_cat.py (default: radio_cat.py beside ale-scan)\n"
        "  --scan-squelch DB|off  openALE's stage-1 scan squelch (default off, openALE's default: every tonal block\n"
        "                       counts). DB: a tonal block counts toward the 8-FSK detection only when its tone\n"
        "                       is DB above the noise floor learned from the decoder's own non-tonal blocks.\n"
        "                       Gates the detection (and so the hold) only, never the word decoder; on real\n"
        "                       receiver audio any margin loses calls that start late in a visit\n"
        "  --cat-p95-ms N       the CAT time's p95, ms, over the data file's settle_s.cat (the walk's measure)\n"
        "  --settle-ms N        the settle, ms, over the data file's settle_s.after_set (the walk's measure)\n"
        "  --audio-file HZ=FILE test: raw S16LE 48 kHz mono for the dial HZ, at the radio's pace, in place of\n"
        "                       arecord (repeat per dial; a dial with no file is silence)\n"
        "  --replay HZ=FILE     test: CS16 file for the window at tuner HZ (repeat per window)\n"
        "  --t0 UNIX            test: UTC of replay sample 0 (default 1700000000)\n"
        "  --replay-realtime    test: deliver replay samples at the radio's pace\n"
        "  --replay-live        test: as --replay-realtime, through the RSP2's sample queue: a reader\n"
        "                       that falls behind loses samples to zero fill and skips, as on air\n"
        "  --local-pace F       test: decode here no faster than F x real time (a loaded radio host)\n"
        "  --engine-lag-cap S   on a radio, a visit waits at most S s past the dwell for an engine\n"
        "                       behind real time (default 5); the engine decodes it all later\n"
        "decoding:\n"
        "  --engine HOST:PORT   decode on an ale-engine there (default: here); on the station, its own\n"
        "routing to an overflow engine (docs/decode-routing.md; needs --engine):\n"
        "  --overflow-engine HOST:PORT  the big brain that takes new visits while the station's\n"
        "                       engine is behind\n"
        "  --route-hand-off S   backlog above S s ... (default 30)\n"
        "  --route-hand-off-sustain S  ... for S s: new visits go to the overflow engine (default 60)\n"
        "  --route-return S     backlog below S s ... (default 5)\n"
        "  --route-return-sustain S  ... for S s: they come back to the station (default 120)\n"
        "  --route-hard S       backlog above S s: hand off at once; with no engine able to take a\n"
        "                       visit, spool it (default 120)\n"
        "  --spool DIR          visits no engine can take now go to disk here and drain later\n"
        "  --spool-fallback DIR the spool once DIR stops taking writes\n"
        "  --results DIR        captures and verdicts the overflow engine sends back (and the station\n"
        "                       engine's captures, for verdicts handed to the overflow engine)\n"
        "  --results-fallback DIR  results once DIR stops taking writes\n"
        "  --remote-results DIR the overflow engine's own captures, when they go apart from --results\n"
        "                       (the station's captures on its fallback)\n"
        "  --verdicts-fallback DIR verdicts for the station's own captures (verdict jobs) once DIR\n"
        "                       stops taking writes, apart from the overflow engine's captures\n"
        "                       (default: --results-fallback)\n"
        "  --offsets LIST       frequency offsets to search, Hz (default 0 here, the full\n"
        "                       0,+-125..+-500 on an engine)\n"
        "  --max-fec N          drop words needing more than N Golay corrections, 0..24 (default 3);\n"
        "                       an engine uses this too unless it is given its own --max-fec\n"
        "  --soft               soft decisions here (as ale-rx --soft); an engine takes its own --soft\n"
        "  --hold-secs S        stay on a window until S seconds after its last sign of traffic (default 1)\n"
        "  --max-hold-secs S    but at most this long in one visit (default 120)\n"
        "  --threads N          worker threads (default: all cores)\n"
        "clock sync:\n"
        "  --wwv-live PATH      phoenix-wwv wwv_live: fed WWV I/Q (500 kS/s) during the plan's wwv blocks\n"
        "  --wwv-args ARGS      extra wwv_live options (e.g. \"-l local/wwv/events.log\")\n"
        "  --wwv-dir DIR        anchor, clock fix and wwv_live.log go here (default local/wwv)\n"
        "  --wwv-first-mins M   first WWV block at least M minutes: cold start to CONFIRMED (default 40)\n"
        "  --wwv-bands LIST     WWV bands to scan for \"wwv auto\", MHz (default 2.5,5,10,15,20,25)\n"
        "  --wwv-min-cn0 DB     skip clock sync if no band's carrier reaches DB dB-Hz (default 40)\n"
        "  --wwv-retry-mins M   a block that did not confirm is tried again after M minutes, doubling\n"
        "                       up to the plan's interval (default 15)\n"
        "  --cycles N           stop after N passes over the windows (default 0 = forever)\n"
        "  --stop-at UNIX       exit cleanly at the first visit end after this UTC (schedules)\n"
        "  --no-wwv             skip WWV clock-sync blocks this run (e.g. during a net)\n"
        "  --wwv-defer-mins M   no WWV block in this run's first M minutes; later ones as before (a restart\n"
        "                       for a new build scans ALE at once: Alex, 2026-12-01)\n"
        "control (off unless --control is given):\n"
        "  --control PATH       local control socket (mode 0600): status, hold, release, record, plan\n"
        "  --plan-dir DIR       where \"plan NAME\" looks for NAME or NAME.plan (default: --plan's directory)\n"
        "  --control-peer-unit UNIT  serve only a peer in system unit UNIT's control group (the\n"
        "                       station controller, gale-rx.service), on top of the uid check\n"
        "  --trim-file FILE     \"trim on|off\" on the control socket is kept here; \"on\" in it at start\n"
        "                       scans only the auto channels of the plan's trimmable services\n"
        "services (docs/station-controller.md, \"The scanner\"):\n"
        "  --default-service S  the service of a plan that names none\n"
        "  --services S1,S2     the services this run may scan; a plan naming another is refused\n"
        "identity (receive only: shown in status, never sent):\n"
        "  --own FILE           the station's own address(es) for a service, one per line (#\n"
        "                       comments); read at start and again on SIGHUP or \"reload-identity\"\n"
        "                       on the control socket, without a restart. With --own, SIGHUP reloads\n"
        "                       it instead of stopping the scan\n"
        "  -v, --verbose        one stderr line per window visit\n");
}

struct Window {
    double center_hz;
    std::vector<double> dials_hz;
};

// A channel's own line in the plan ("chan HZ LABEL SERVICE [plus] [auto]"): what it is
// called on screen (never its frequency), and which service it belongs to
// (docs/station-controller.md, "The scanner"). LABEL "-" is no label: the channel is named by
// its place. No service's name is in this code: a plan names its services, from the tables.
struct ChanMeta {
    std::string label, service;
    bool plus = false, autoc = false;  // HFLINK's NET+ mark; automatic control allowed on it
};

struct Plan {
    std::map<long long, std::string> record;  // dial Hz -> label: record whole visits (nets)
    double rate = 8e6, bw_khz = 7000, dwell = 2.0;
    double scan_rate = 0;  // the plan's scan_rate line, channels per second (0: none; the dwell holds it)
    double wwv_hz = 0, wwv_every_min = 60, wwv_mins = 25;
    std::vector<Window> windows;
    std::vector<std::string> services;        // "service S", "services S1 S2 ...", or --default-service
    std::string default_service;              // a dial with no chan line: the plan's one service
    std::set<std::string> local_only;         // "local-only S": never the overflow engine or the spool
    std::set<std::string> trimmable;          // "trimmable S": "trim on" keeps only S's auto channels
    std::map<long long, ChanMeta> chan;       // dial Hz -> its chan line
    bool audio_receiver = false;              // "receiver audio": one channel's audio, not wideband I/Q (cat-audio)
};

// A full pass over a plan's windows longer than this is reported in status (cycle_long),
// so the kiosk can offer the trim (design section 7).
constexpr double LONG_CYCLE_S = 15.0;

// --default-service: the service of a plan that names none (a net slot's plan of the service
// whose schedule it is). --services: the services this run was launched with; a plan naming
// any other is refused, at start and on a switch, so no service is scanned without its folders.
std::string default_service_arg;
std::set<std::string> launch_services;

// A service name as the tables have one (tools/services.py): 1 to 16 of a-z 0-9 -, a letter
// first; "both" is never one.
inline bool valid_service(const std::string& s) {
    if (s.empty() || s.size() > 16 || s[0] < 'a' || s[0] > 'z' || s == "both") return false;
    for (char c : s)
        if (!((c >= 'a' && c <= 'z') || (c >= '0' && c <= '9') || c == '-')) return false;
    return true;
}

// The service of the channel on this dial: its chan line's, else the plan's one service.
inline const std::string& service_of(const Plan& p, long long hz) {
    auto it = p.chan.find(hz);
    return it != p.chan.end() ? it->second.service : p.default_service;
}

// A local-only window: its channels' service never goes to the overflow engine or the spool
// (its table's overflow_engine false). load_plan keeps each window to one service.
inline bool window_local_only(const Plan& p, size_t w) {
    if (w >= p.windows.size() || p.windows[w].dials_hz.empty()) return false;
    return p.local_only.count(service_of(p, std::llround(p.windows[w].dials_hz[0]))) > 0;
}

bool load_plan(const char* path, Plan& p, std::string& err) {
    std::ifstream f(path);
    if (!f) { err = std::string(path) + ": cannot open"; return false; }
    std::string line;
    int n = 0;
    std::vector<std::pair<int, std::string>> lonly, trims;
    auto add_service = [&](const std::string& sv) {
        if (!valid_service(sv)) {
            err = "line " + std::to_string(n) + ": " + (sv == "both" ? std::string("\"both\" is retired: a merged plan names its services (tools/merge_plan.py)")
                                                                         : "not a service name");
            return false;
        }
        if (std::find(p.services.begin(), p.services.end(), sv) == p.services.end()) p.services.push_back(sv);
        return true;
    };
    while (std::getline(f, line)) {
        ++n;
        if (line.empty() || line[0] == '#') continue;
        std::istringstream s(line);
        std::string key;
        s >> key;
        if (key == "rate") s >> p.rate;
        else if (key == "bw_khz") s >> p.bw_khz;
        else if (key == "dwell") s >> p.dwell;
        else if (key == "scan_rate") s >> p.scan_rate;  // channels per second: the dwell above was made from it
        else if (key == "receiver") {
            // "receiver audio": the plan of a receiver of one channel's audio (tools/qrg_plan.py --audio-receiver)
            std::string kind;
            s >> kind;
            if (kind != "audio") { err = "line " + std::to_string(n) + ": receiver audio"; return false; }
            p.audio_receiver = true;
        }
        else if (key == "voice") {
            // voice HZ[:LABEL] ...: capture voice traffic on these channels (and hold)
            std::string tok;
            while (s >> tok) {
                auto c = tok.find(':');
                p.record[std::atoll(tok.substr(0, c).c_str())] =
                    "+voice:" + (c == std::string::npos ? "" : tok.substr(c + 1));
            }
        }
        else if (key == "record") {
            // record HZ[:LABEL] ...: channels to record continuously (scheduled nets)
            std::string tok;
            while (s >> tok) {
                auto c = tok.find(':');
                p.record[std::atoll(tok.substr(0, c).c_str())] = c == std::string::npos ? "" : tok.substr(c + 1);
            }
        }
        else if (key == "service" || key == "world" || key == "services") {
            // "world S" is read as "service S" for one release.
            std::string sv;
            int got = 0;
            while (s >> sv) {
                if (!add_service(sv)) return false;
                ++got;
            }
            if (got == 0 || (key != "services" && got != 1)) {
                err = "line " + std::to_string(n) + ": " + key + (key == "services" ? " S1 S2 ..." : " S");
                return false;
            }
            continue;
        }
        else if (key == "local-only" || key == "trimmable") {
            std::string sv;
            s >> sv;
            (key == "local-only" ? lonly : trims).push_back({n, sv});
        }
        else if (key == "chan") {
            // chan HZ LABEL SERVICE [plus] [auto]
            double hz = 0;
            ChanMeta m;
            std::string flag;
            s >> hz >> m.label >> m.service;
            if (s.fail() || (m.label != "-" && !gale::ctl::valid_token(m.label)) || !valid_service(m.service)) {
                err = "line " + std::to_string(n) + ": chan HZ LABEL SERVICE [plus] [auto]";
                return false;
            }
            if (m.label == "-") m.label.clear();
            while (s >> flag) {
                if (flag == "plus") m.plus = true;
                else if (flag == "auto") m.autoc = true;
                else { err = "line " + std::to_string(n) + ": unknown chan flag " + flag; return false; }
            }
            p.chan[std::llround(hz)] = m;
            continue;
        }
        else if (key == "wwv") {
            // "wwv auto EVERY MINS" scans the WWV bands for the strongest each block;
            // "wwv HZ EVERY MINS" fixes one band.
            std::string f;
            s >> f >> p.wwv_every_min >> p.wwv_mins;
            p.wwv_hz = f == "auto" ? -1 : std::atof(f.c_str());
        }
        else if (key == "window") {
            Window w;
            s >> w.center_hz;
            double d;
            while (s >> d) w.dials_hz.push_back(d);
            if (w.dials_hz.empty()) { err = "line " + std::to_string(n) + ": window with no channels"; return false; }
            p.windows.push_back(std::move(w));
        } else { err = "line " + std::to_string(n) + ": unknown key " + key; return false; }
        if (s.fail() && !s.eof()) { err = "line " + std::to_string(n) + ": bad value"; return false; }
    }
    if (p.windows.empty()) { err = "plan has no windows"; return false; }
    if (p.services.empty()) {
        if (default_service_arg.empty()) { err = "the plan names no service (a service line, or --default-service)"; return false; }
        p.services.push_back(default_service_arg);
    }
    if (p.services.size() == 1) p.default_service = p.services[0];
    auto named = [&](const std::string& sv) { return std::find(p.services.begin(), p.services.end(), sv) != p.services.end(); };
    for (auto& [ln, sv] : lonly) {
        if (!named(sv)) { err = "line " + std::to_string(ln) + ": local-only " + sv + ": not a service of this plan"; return false; }
        p.local_only.insert(sv);
    }
    for (auto& [ln, sv] : trims) {
        if (!named(sv)) { err = "line " + std::to_string(ln) + ": trimmable " + sv + ": not a service of this plan"; return false; }
        p.trimmable.insert(sv);
    }
    if (!launch_services.empty())
        for (auto& sv : p.services)
            if (!launch_services.count(sv)) { err = "service " + sv + " is not one this scanner was started with (--services)"; return false; }
    // Every chan line names a channel of a window and a service of the plan; every channel has
    // a service; and each window holds one service only (tools/merge_plan.py packs them so): the
    // station never forwards between networks, and a local-only service's windows stay here.
    for (auto& [hz, m] : p.chan) {
        bool found = false;
        for (auto& w : p.windows)
            for (double d : w.dials_hz) found = found || std::llround(d) == hz;
        const std::string name = m.label.empty() ? "(unlabelled)" : m.label;
        if (!found) { err = "chan " + name + " is in no window"; return false; }
        if (!named(m.service)) { err = "chan " + name + " is " + m.service + ", not a service of this plan"; return false; }
    }
    for (size_t w = 0; w < p.windows.size(); ++w) {
        std::string first;
        for (double d : p.windows[w].dials_hz) {
            const std::string& sv = service_of(p, std::llround(d));
            if (sv.empty()) { err = "window " + std::to_string(w + 1) + ": a channel with no chan line in a plan of several services"; return false; }
            if (first.empty()) first = sv;
            else if (sv != first) { err = "window " + std::to_string(w + 1) + " mixes channels of two services"; return false; }
        }
    }
    return true;
}

// ---- trim (docs/station-controller.md, "scan_trim") ----------------------------------------
// "trim on" scans only the channels marked auto of each trimmable service: every other channel
// of such a service leaves its window, and a window left empty goes. Other services' channels,
// record and voice lines and the windows' tuning are untouched. The setting is kept in
// --trim-file ("on" or "off"), so a restart or the next slot's run keeps it. The station
// controller trims by the plan it builds instead, and gives no --trim-file.
std::string trim_path;                    // --trim-file; empty: no trim here
std::atomic<bool> trim_active{false};

Plan trimmed(const Plan& in) {
    Plan out = in;
    out.windows.clear();
    for (auto& w : in.windows) {
        Window k{w.center_hz, {}};
        for (double d : w.dials_hz) {
            const long long hz = std::llround(d);
            auto it = in.chan.find(hz);
            const bool trims = in.trimmable.count(service_of(in, hz)) > 0;
            const bool autoc = it != in.chan.end() && it->second.autoc;
            if (!trims || autoc) k.dials_hz.push_back(d);
            else out.chan.erase(hz);
        }
        if (!k.dials_hz.empty()) out.windows.push_back(std::move(k));
    }
    return out;
}

bool read_trim_file() {
    std::ifstream f(trim_path);
    std::string w;
    return f && (f >> w) && w == "on";
}

bool write_trim_file(bool on, std::string& err) {
    const std::string tmp = trim_path + ".tmp";
    FILE* f = std::fopen(tmp.c_str(), "we");
    if (!f) { err = "cannot write " + tmp; return false; }
    const bool ok = std::fprintf(f, "%s\n", on ? "on" : "off") > 0 && std::fflush(f) == 0 && ::fsync(fileno(f)) == 0;
    if (std::fclose(f) != 0 || !ok || std::rename(tmp.c_str(), trim_path.c_str()) != 0) {
        ::unlink(tmp.c_str());
        err = "cannot write " + trim_path;
        return false;
    }
    return true;
}

// The plan as loaded, before any trim: what "trim off" goes back to. Set at start and by
// "plan NAME".
std::mutex full_m;
std::shared_ptr<const Plan> full_plan;
std::string full_name;

// ---- the service of each word -----------------------------------------------------------
// Every word ale-scan prints carries "service": its channel's chan line, or the plan's one
// service. It carries "world" with the same value for one release. Set from the plan in use
// (at start and at a plan switch). It carries "label" too, its chan line's label, when that
// line names one (docs/station-controller.md, "What a row holds": a word row names its channel
// by label, never by dial), whichever engine decoded it.
struct ServiceMap {
    std::string fallback;
    std::map<long long, std::string> by_hz;
    std::map<long long, std::string> label_hz;  // dial Hz -> its chan line's label (none: "-")
};
std::shared_ptr<const ServiceMap> word_services = std::make_shared<ServiceMap>();

void set_word_services(const Plan& p) {
    auto m = std::make_shared<ServiceMap>();
    m->fallback = p.default_service;
    for (auto& [hz, c] : p.chan) {
        m->by_hz[hz] = c.service;
        if (!c.label.empty()) m->label_hz[hz] = c.label;
    }
    std::atomic_store(&word_services, std::shared_ptr<const ServiceMap>(m));
}

// The word line with "service" (and "world") put first, and its chan line's "label" where the
// line has none, from its "khz" (a line that has a service already is left as it is: the engine
// that wrote it tagged it from the same plan's chan lines).
std::string with_service(const std::string& js) {
    if (js.empty() || js[0] != '{' || js.find("\"service\":") != std::string::npos) return js;
    auto m = std::atomic_load(&word_services);
    std::string w = m->fallback, label;
    auto k = js.find("\"khz\":");
    if (k != std::string::npos) {
        const long long hz = std::llround(std::atof(js.c_str() + k + 6) * 1e3);
        auto it = m->by_hz.lower_bound(hz - 1);
        if (it != m->by_hz.end() && it->first <= hz + 1) w = it->second;
        auto lt = m->label_hz.lower_bound(hz - 1);
        if (lt != m->label_hz.end() && lt->first <= hz + 1) label = lt->second;
    }
    // A label is a plan token (gale::ctl::valid_token at the plan's read): written into JSON as is.
    const bool add_label = !label.empty() && js.find("\"label\":") == std::string::npos;
    return "{\"service\":\"" + w + "\",\"world\":\"" + w + "\"," + (add_label ? "\"label\":\"" + label + "\"," : "")
           + js.substr(1);
}

using Chans = std::vector<std::vector<std::unique_ptr<gale::Channel>>>;

// Channelizers per window (filters and AGC level carry over between visits).
bool build_channels(const Plan& p, Chans& chans, size_t& total, std::string& err) {
    chans.clear();
    chans.resize(p.windows.size());
    total = 0;
    for (size_t w = 0; w < p.windows.size(); ++w) {
        for (double d : p.windows[w].dials_hz) {
            try {
                chans[w].push_back(std::make_unique<gale::Channel>(p.rate, p.windows[w].center_hz, d));
            } catch (const std::exception& e) {
                char b[160];
                std::snprintf(b, sizeof b, "window %zu channel %zu: ", w + 1, chans[w].size() + 1);
                err = b + std::string(e.what());
                return false;
            }
            ++total;
        }
    }
    return true;
}

// ---- identity (--own) -----------------------------------------------------------------
// The own address(es) of a service, from a local file (docs/amateur-world.md, "Identity").
// ale-scan only receives: the identity is shown in status and logged, never transmitted.
// Read at start, and again on SIGHUP (a thread of its own, never the radio path) or on the
// control socket's reload-identity. The file as it is now is the identity: no valid address
// in it (empty, missing, unreadable or malformed) is no call set, which is LISTEN ONLY
// (status "listen_only": true), and own_error says why when it was not simply empty.
struct Identity {
    std::mutex m;
    std::string path;                // empty: no --own
    std::vector<std::string> addrs;  // valid, upper case, in file order, no repeats; empty: listen only
    std::string err;                 // what was wrong with the file ("" when nothing was)
    unsigned long reads = 0;         // reads made
};
Identity identity;
std::atomic<bool> identity_hup{false};
void on_identity_hup(int) { identity_hup.store(true); }

// An ALE address as gale-term reads one (tools/gale_term.py ADDR_RE): 1..15 of A-Z 0-9 @.
bool valid_address(const std::string& a) {
    if (a.empty() || a.size() > 15) return false;
    for (char ch : a)
        if (!((ch >= 'A' && ch <= 'Z') || (ch >= '0' && ch <= '9') || ch == '@')) return false;
    return true;
}

// Reads identity.path. Logs one line. True when a call is set (not listen only).
bool reload_identity() {
    std::string path;
    {
        std::lock_guard<std::mutex> lk(identity.m);
        path = identity.path;
    }
    if (path.empty()) return false;
    std::vector<std::string> got;
    std::string err;
    struct stat st;
    std::ifstream f(path);
    if (::stat(path.c_str(), &st) != 0) {
        err = "no file " + path;
    } else if (!f) {
        err = "cannot read " + path;
    } else {
        std::string line;
        int n = 0, bad = 0;
        while (std::getline(f, line) && ++n <= 64) {
            auto h = line.find('#');
            if (h != std::string::npos) line.erase(h);
            std::istringstream ls(line);
            std::string a;
            if (!(ls >> a)) continue;
            for (auto& ch : a) ch = static_cast<char>(std::toupper(static_cast<unsigned char>(ch)));
            if (!valid_address(a)) ++bad;
            else if (std::find(got.begin(), got.end(), a) == got.end()) got.push_back(a);
        }
        if (bad) err = std::to_string(bad) + " line(s) of " + path + " not an address (1-15 of A-Z 0-9 @)";
    }
    std::string list;
    {
        std::lock_guard<std::mutex> lk(identity.m);
        identity.err = err;
        identity.addrs = got;
        ++identity.reads;
        for (auto& a : identity.addrs) list += (list.empty() ? "" : " ") + a;
    }
    std::fprintf(stderr, "ale-scan: identity from %s: %s%s%s\n", path.c_str(),
                 list.empty() ? "no call set: LISTEN ONLY" : list.c_str(), err.empty() ? "" : "; ", err.c_str());
    return !got.empty();
}

// ---- the cue: a call to this station heard while scanning (src/scan_cue.h) ------------------------
// Each word printed is checked against the own addresses: a TO word with one's first word is noted,
// and the station controller takes it with "cues SEQ" (MIL-STD-188-141B A.5.5.3.2). Never keys.
gale::cue::Ring cues;

void note_cue(const std::string& line) {
    std::vector<std::string> own;
    {
        std::lock_guard<std::mutex> lk(identity.m);
        if (identity.addrs.empty()) return;
        own = identity.addrs;
    }
    gale::cue::Cue c;
    if (gale::cue::call_to_own(line, own, c)) cues.add(std::move(c));
}

std::string cues_json(long since) {
    uint64_t newest = 0;
    auto got = cues.after(static_cast<uint64_t>(since), newest);
    std::string o = "{\"ok\":true,\"seq\":" + std::to_string(newest) + ",\"cues\":[";
    for (size_t i = 0; i < got.size(); ++i) {
        char b[160];
        std::snprintf(b, sizeof b, "{\"seq\":%llu,\"unix\":%.3f,\"khz\":%.3f,\"window\":%ld,\"service\":",
                      static_cast<unsigned long long>(got[i].seq), got[i].t_unix, got[i].khz, got[i].window);
        o += (i ? "," : "") + std::string(b) + gale::ctl::json_str(got[i].service) + ",\"chars\":" +
             gale::ctl::json_str(got[i].chars) + "}";
    }
    return o + "]}";
}

// The identity as JSON fields (",\"own\":[...],\"own_error\":...") or "" without --own.
std::string identity_json() {
    std::lock_guard<std::mutex> lk(identity.m);
    if (identity.path.empty()) return "";
    std::string o = ",\"own\":[";
    for (size_t i = 0; i < identity.addrs.size(); ++i) o += (i ? "," : "") + gale::ctl::json_str(identity.addrs[i]);
    o += "],\"own_error\":" + (identity.err.empty() ? std::string("null") : gale::ctl::json_str(identity.err));
    o += std::string(",\"listen_only\":") + (identity.addrs.empty() ? "true" : "false");
    return o;
}

// ---- control socket (src/control_socket.h) ------------------------------------------
// What the control thread may know of the plan in use. Made with the plan, never changed.
struct PlanView {
    std::string name;
    double rate = 0, bw_khz = 0;
    std::vector<std::vector<double>> dials;   // per window, Hz
    std::map<long long, std::string> labels;  // dial Hz -> record/voice label, or its chan label
    std::vector<std::string> services;
    std::string default_service;
    std::map<long long, ChanMeta> chan;
    double cycle_s = 0;
    std::set<std::string> trimmable_services;
    size_t trimmable = 0, trimmable_auto = 0;  // channels of trimmable services, and those marked auto
    // Per service, by the names the plan's service lines carry (from the tables): its channels in
    // the plan, and of those the ones marked auto. Every service of the plan has a row, 0 or more.
    std::map<std::string, size_t> service_channels, service_auto;
};

std::shared_ptr<const PlanView> make_view(const Plan& p, const std::string& name) {
    auto v = std::make_shared<PlanView>();
    v->name = name;
    v->rate = p.rate;
    v->bw_khz = p.bw_khz;
    for (auto& w : p.windows) v->dials.push_back(w.dials_hz);
    for (auto& [hz, lab] : p.record) {
        std::string l = lab.rfind("+voice:", 0) == 0 ? lab.substr(7) : lab;
        if (!l.empty()) v->labels[hz] = l;
    }
    v->services = p.services;
    v->default_service = p.default_service;
    v->trimmable_services = p.trimmable;
    v->chan = p.chan;
    v->cycle_s = static_cast<double>(p.windows.size()) * p.dwell;
    for (auto& [hz, m] : p.chan)
        if (!v->labels.count(hz) && !m.label.empty()) v->labels[hz] = m.label;
    for (auto& s : p.services) v->service_channels[s] = v->service_auto[s] = 0;
    for (auto& w : p.windows)
        for (double d : w.dials_hz) {
            const long long hz = std::llround(d);
            const std::string svc = service_of(p, hz);
            auto it = p.chan.find(hz);
            const bool autoc = it != p.chan.end() && it->second.autoc;
            ++v->service_channels[svc];
            v->service_auto[svc] += autoc ? 1 : 0;
            if (!p.trimmable.count(svc)) continue;
            ++v->trimmable;
            if (autoc) ++v->trimmable_auto;
        }
    return v;
}

// A plan loaded and its channels built on the control thread, for the scan loop to take.
struct Prepared {
    Plan plan;
    Chans chans;
    size_t total = 0;
    std::shared_ptr<const PlanView> view;
};

// An operator hold: a window held until release or a stream time, perhaps recording
// one of its channels.
struct HoldState {
    bool on = false;
    size_t w = 0;         // 0-based window
    double secs = 0;      // asked for (0: until release)
    double until = 0;     // stream UTC it ends (0: until release); set when the loop takes it
    long rec_c = -1;      // channel index in the window being recorded, -1: none
    std::string rec_label;
};

// Limits on a plan sent by "plan NAME", far above any real plan (the largest on Gangleri
// was 466 bytes on 2026-11-22): its filters are designed on the control thread, and a
// huge plan would keep it busy past the client's wait.
constexpr long long MAX_PLAN_BYTES = 64 * 1024;
constexpr size_t MAX_PLAN_WINDOWS = 64, MAX_PLAN_CHANNELS = 256;

// What the scan loop publishes for `status`.
struct Pub {
    std::shared_ptr<const PlanView> view;
    std::string state = "starting";  // scan, held, recording, wwv, stopping
    HoldState held;
    uint32_t visit = 0;
    unsigned long long visits = 0;
    long wwv_blocks = 0;
    bool clock_valid = false, count_valid = false, engine_up = false, remote = false;
    double last_wwv = 0;
    std::string note;  // what the loop last did with an order
    unsigned long long plan_switches = 0;
};

// Shared between the control thread and the scan loop. The scan loop's per-block cost is
// two relaxed stores and one load (`pending`). It touches `m` only with try_lock, so it
// never waits for the control thread: a publish or an order it cannot take now is done
// at the next block.
struct Control {
    std::atomic<bool> pending{false};
    std::atomic<size_t> window{0};       // 1-based window of the visit in hand (0: none)
    std::atomic<double> visit_s{0};      // seconds into it
    std::atomic<double> stream_now{0};   // stream UTC of the latest block

    std::mutex m;
    // Orders: written by the control thread, taken by the scan loop.
    bool hold_order = false;
    HoldState want;
    std::unique_ptr<Prepared> next;
    bool switch_pending = false;         // a plan is loaded and not yet in use
    std::unique_ptr<Prepared> retired;   // the plan a switch replaced, freed by the control thread
    std::string plan_dir;
    Pub pub;
};

std::string fmt_num(double v, const char* f = "%.3f") {
    char b[64];
    std::snprintf(b, sizeof b, f, v);
    return b;
}

std::string status_json(Control& c) {
    const size_t win = c.window.load(std::memory_order_relaxed);
    const double vs = c.visit_s.load(std::memory_order_relaxed), sn = c.stream_now.load(std::memory_order_relaxed);
    Pub p;
    bool switching;
    {
        std::lock_guard<std::mutex> lk(c.m);  // a copy only: the string is built outside the lock
        p = c.pub;
        switching = c.switch_pending;
    }
    std::string o = "{\"ok\":true,\"state\":" + gale::ctl::json_str(p.state);
    o += ",\"plan\":" + gale::ctl::json_str(p.view ? p.view->name : "");
    o += ",\"windows\":" + std::to_string(p.view ? p.view->dials.size() : 0);
    o += ",\"window\":" + std::to_string(win);
    // Screens show labels, never frequencies (Alex, 2026-11-26; only the CHANNELS editor
    // shows one): no field here carries a frequency. The window's channels, in window order,
    // as the core's scanner_status names them (appliance-core docs/api.md): channels, each
    // one's name (its label, else its place W<window>C<channel>, 1-based); channel_labels
    // (null: none); channel_count; and channel_services (channel_worlds, the same, one release).
    const size_t nch = p.view && win >= 1 && win <= p.view->dials.size() ? p.view->dials[win - 1].size() : 0;
    o += ",\"channels\":[";
    for (size_t i = 0; i < nch; ++i) {
        auto it = p.view->labels.find(std::llround(p.view->dials[win - 1][i]));
        o += (i ? "," : "") + gale::ctl::json_str(it != p.view->labels.end() && !it->second.empty()
                                                  ? it->second
                                                  : "W" + std::to_string(win) + "C" + std::to_string(i + 1));
    }
    o += "],\"channel_count\":" + std::to_string(nch);
    o += ",\"channel_labels\":[";
    if (p.view && win >= 1 && win <= p.view->dials.size())
        for (size_t i = 0; i < p.view->dials[win - 1].size(); ++i) {
            auto it = p.view->labels.find(std::llround(p.view->dials[win - 1][i]));
            o += (i ? "," : "") + (it == p.view->labels.end() ? std::string("null") : gale::ctl::json_str(it->second));
        }
    std::string svcs;
    if (p.view && win >= 1 && win <= p.view->dials.size())
        for (size_t i = 0; i < p.view->dials[win - 1].size(); ++i) {
            auto it = p.view->chan.find(std::llround(p.view->dials[win - 1][i]));
            svcs += (i ? "," : "") + gale::ctl::json_str(it == p.view->chan.end() ? p.view->default_service : it->second.service);
        }
    o += "],\"channel_services\":[" + svcs + "],\"channel_worlds\":[" + svcs + "]";
    o += ",\"services\":[";
    if (p.view)
        for (size_t i = 0; i < p.view->services.size(); ++i) o += (i ? "," : "") + gale::ctl::json_str(p.view->services[i]);
    o += "]";
    // "world", one release: the one service, or "both" for a plan of several.
    o += ",\"world\":" + gale::ctl::json_str(!p.view ? "" : p.view->services.size() == 1 ? p.view->services[0] : "both");
    o += ",\"cycle_s\":" + fmt_num(p.view ? p.view->cycle_s : 0, "%.1f");
    o += std::string(",\"cycle_long\":") + (p.view && p.view->cycle_s > LONG_CYCLE_S ? "true" : "false");
    // trimmable_channels and trimmable_auto_channels: the trim's sums over the trimmable services.
    const std::string tc = std::to_string(p.view ? p.view->trimmable : 0), ta = std::to_string(p.view ? p.view->trimmable_auto : 0);
    o += ",\"trimmable_channels\":" + tc + ",\"trimmable_auto_channels\":" + ta;
    // service_channels and service_auto_channels: per service, keyed by the service names of the
    // plan (the tables'), its channels in the plan and those marked auto. No service name in code.
    static const std::map<std::string, size_t> none;
    for (auto [key, mp] : {std::pair{"service_channels", p.view ? &p.view->service_channels : &none},
                           std::pair{"service_auto_channels", p.view ? &p.view->service_auto : &none}}) {
        o += std::string(",\"") + key + "\":{";
        {
            const auto& m = *mp;
            bool first = true;
            for (auto& [svc, n] : m) {
                o += (first ? "" : ",") + gale::ctl::json_str(svc) + ":" + std::to_string(n);
                first = false;
            }
        }
        o += "}";
    }
    // The trim the kiosk may offer: a cycle over LONG_CYCLE_S, with channels of a trimmable
    // service that are not marked auto to drop. trim_channels: the labels the trim keeps.
    const bool trim = p.view && p.view->cycle_s > LONG_CYCLE_S && p.view->trimmable_auto > 0
                      && p.view->trimmable_auto < p.view->trimmable;
    o += std::string(",\"trim_available\":") + (trim ? "true" : "false");
    o += std::string(",\"trim_active\":") + (trim_active.load() ? "true" : "false");
    o += ",\"trim_channels\":[";
    if (p.view) {
        bool first = true;
        for (auto& [hz, m] : p.view->chan)
            if (m.autoc && !m.label.empty() && p.view->trimmable_services.count(m.service)) {
                o += (first ? "" : ",") + gale::ctl::json_str(m.label);
                first = false;
            }
    }
    o += "]";
    o += ",\"visit\":" + std::to_string(p.visit) + ",\"visit_s\":" + fmt_num(vs, "%.2f");
    o += ",\"visits\":" + std::to_string(p.visits) + ",\"stream_unix\":" + fmt_num(sn);
    if (p.held.on) {
        o += ",\"hold\":{\"window\":" + std::to_string(p.held.w + 1);
        o += ",\"left_s\":" + (p.held.until > 0 ? fmt_num(std::max(0.0, p.held.until - sn), "%.1f")
                                                : fmt_num(p.held.secs, "%.1f"));
        if (p.held.rec_c >= 0 && p.view && p.held.w < p.view->dials.size()
            && static_cast<size_t>(p.held.rec_c) < p.view->dials[p.held.w].size())
            o += ",\"record_channel\":" + std::to_string(p.held.rec_c + 1)
                 + ",\"record_label\":" + gale::ctl::json_str(p.held.rec_label);
        o += "}";
    } else {
        o += ",\"hold\":null";
    }
    o += std::string(",\"order_pending\":") + (c.pending.load() ? "true" : "false");
    o += std::string(",\"plan_pending\":") + (switching ? "true" : "false");
    o += std::string(",\"engine\":") + (p.engine_up ? "true" : "false");
    o += std::string(",\"visit_remote\":") + (p.remote ? "true" : "false");
    o += std::string(",\"clock\":\"") + (p.clock_valid ? "wwv" : "host") + "\"";
    o += std::string(",\"clock_counter\":") + (p.count_valid ? "true" : "false");
    o += ",\"wwv_blocks\":" + std::to_string(p.wwv_blocks);
    o += ",\"last_wwv_unix\":" + fmt_num(p.last_wwv);
    o += ",\"plan_switches\":" + std::to_string(p.plan_switches);
    o += ",\"note\":" + gale::ctl::json_str(p.note);
    o += identity_json() + "}";
    return o;
}

// The control thread's side of one command: validate against the plan in use, then
// post the order. It never waits for the scan loop.
std::string handle_command(Control& c, const std::string& line) {
    {
        std::unique_ptr<Prepared> old;  // a replaced plan is freed here, not on the scan thread
        {
            std::lock_guard<std::mutex> lk(c.m);
            old = std::move(c.retired);
        }
    }
    gale::ctl::Command cmd;
    std::string err;
    if (!gale::ctl::parse(line, cmd, err)) return gale::ctl::error_reply(err);
    if (cmd.op == gale::ctl::Op::Status) return status_json(c);
    if (cmd.op == gale::ctl::Op::Cues) return cues_json(cmd.since);
    if (cmd.op == gale::ctl::Op::ReloadIdentity) {
        {
            std::lock_guard<std::mutex> lk(identity.m);
            if (identity.path.empty()) return gale::ctl::error_reply("reload-identity: no --own file given");
        }
        reload_identity();
        return "{\"ok\":true" + identity_json() + "}";
    }
    if (cmd.op == gale::ctl::Op::Trim) {
        if (trim_path.empty()) return gale::ctl::error_reply("trim: no --trim-file (this scanner's trim is the station controller's plan)");
        std::shared_ptr<const Plan> full;
        std::string name;
        {
            std::lock_guard<std::mutex> lk(full_m);
            full = full_plan;
            name = full_name;
        }
        bool switching;
        {
            std::lock_guard<std::mutex> lk(c.m);
            switching = c.switch_pending;
        }
        if (!full) return gale::ctl::error_reply("not ready");
        if (switching) return gale::ctl::error_reply("a plan switch is pending: send it again once status shows plan_pending false");
        std::string err;
        if (!write_trim_file(cmd.on, err)) return gale::ctl::error_reply("trim: " + err);
        trim_active.store(cmd.on);
        auto p = std::make_unique<Prepared>();
        p->plan = cmd.on ? trimmed(*full) : *full;
        if (p->plan.windows.empty()) return gale::ctl::error_reply("trim: no channel would be left");
        if (!build_channels(p->plan, p->chans, p->total, err)) return gale::ctl::error_reply("trim: " + err);
        p->view = make_view(p->plan, name);
        const size_t nw = p->plan.windows.size(), nch = p->total;
        {
            std::lock_guard<std::mutex> lk(c.m);
            c.next = std::move(p);
            c.switch_pending = true;
        }
        c.pending.store(true, std::memory_order_release);
        std::fprintf(stderr, "ale-scan: control: trim %s: %zu channels in %zu windows; switches after this visit\n",
                     cmd.on ? "on" : "off", nch, nw);
        return std::string("{\"ok\":true,\"trim_active\":") + (cmd.on ? "true" : "false") + ",\"windows\":" +
               std::to_string(nw) + ",\"channels\":" + std::to_string(nch) + "}";
    }
    std::shared_ptr<const PlanView> view;
    std::string dir;
    bool engine_up, switching;
    {
        std::lock_guard<std::mutex> lk(c.m);
        view = c.pub.view;
        dir = c.plan_dir;
        engine_up = c.pub.engine_up;
        switching = c.switch_pending;
    }
    if (!view) return gale::ctl::error_reply("not ready");
    // A hold names a window of the plan in use. While a switch is pending, that plan is
    // about to go (and the switch releases holds), so the hold is refused, never lost.
    if (switching && (cmd.op == gale::ctl::Op::Hold || cmd.op == gale::ctl::Op::Record))
        return gale::ctl::error_reply("a plan switch is pending: send it again once status shows plan_pending false");
    auto post = [&](const HoldState& h, const std::string& what, long window) {
        {
            std::lock_guard<std::mutex> lk(c.m);
            c.want = h;
            c.hold_order = true;
        }
        c.pending.store(true, std::memory_order_release);
        std::fprintf(stderr, "ale-scan: control: %s\n", what.c_str());
        std::string r = "{\"ok\":true,\"order\":" + gale::ctl::json_str(what);
        if (window > 0) r += ",\"window\":" + std::to_string(window) + ",\"seconds\":" + fmt_num(h.secs, "%.0f");
        return r + "}";
    };
    if (cmd.op == gale::ctl::Op::Release) return post(HoldState{}, "release", 0);
    if (cmd.op == gale::ctl::Op::Hold) {
        if (static_cast<size_t>(cmd.window) > view->dials.size())
            return gale::ctl::error_reply("hold: plan has " + std::to_string(view->dials.size()) + " window(s)");
        HoldState h;
        h.on = true;
        h.w = static_cast<size_t>(cmd.window - 1);
        h.secs = cmd.seconds;
        return post(h, "hold window " + std::to_string(cmd.window) + " for " + fmt_num(cmd.seconds, "%.0f") + " s",
                    cmd.window);
    }
    if (cmd.op == gale::ctl::Op::Record) {
        if (!engine_up) return gale::ctl::error_reply("record: no engine link; captures are made by ale-engine --captures");
        double khz = 0;
        long long want_hz = -1;
        if (gale::ctl::parse_double(cmd.channel, khz)) {
            want_hz = std::llround(khz * 1e3);
        } else {
            for (auto& [hz, lab] : view->labels)
                if (lab == cmd.channel) { want_hz = hz; break; }
            if (want_hz < 0) return gale::ctl::error_reply("record: no channel labelled " + cmd.channel + " in the plan");
        }
        for (size_t w = 0; w < view->dials.size(); ++w)
            for (size_t ch = 0; ch < view->dials[w].size(); ++ch)
                if (std::llabs(std::llround(view->dials[w][ch]) - want_hz) <= 1) {
                    HoldState h;
                    h.on = true;
                    h.w = w;
                    h.secs = cmd.seconds;
                    h.rec_c = static_cast<long>(ch);
                    auto it = view->labels.find(std::llround(view->dials[w][ch]));
                    std::string lab = it == view->labels.end() ? "" : it->second;
                    h.rec_label = "operator" + (lab.empty() || !gale::ctl::valid_token(lab) ? std::string() : "-" + lab);
                    return post(h, "record window " + std::to_string(w + 1) + " channel " + std::to_string(ch + 1) +
                                       " for " + fmt_num(cmd.seconds, "%.0f") + " s",
                                static_cast<long>(w + 1));
                }
        return gale::ctl::error_reply("record: that channel is not in the plan");
    }
    // plan NAME: load and build here, off the radio path; the loop swaps it in between visits.
    if (dir.empty()) return gale::ctl::error_reply("plan: no plan directory");
    std::string path = dir + "/" + cmd.name;
    struct stat st;
    if (::stat(path.c_str(), &st) != 0 || !S_ISREG(st.st_mode)) path += ".plan";
    if (::stat(path.c_str(), &st) != 0 || !S_ISREG(st.st_mode))
        return gale::ctl::error_reply("plan: no plan " + cmd.name + " in the plan directory");
    // A symlink in the directory may not lead out of it.
    char rdir[PATH_MAX], rpath[PATH_MAX];
    if (!::realpath(dir.c_str(), rdir) || !::realpath(path.c_str(), rpath)
        || std::string(rpath).rfind(std::string(rdir) + "/", 0) != 0)
        return gale::ctl::error_reply("plan: " + cmd.name + " resolves outside the plan directory");
    if (st.st_size > MAX_PLAN_BYTES)
        return gale::ctl::error_reply("plan: file over " + std::to_string(MAX_PLAN_BYTES) + " bytes");
    auto p = std::make_unique<Prepared>();
    if (!load_plan(rpath, p->plan, err)) return gale::ctl::error_reply("plan: " + err);
    size_t nch = 0;
    for (auto& w : p->plan.windows) nch += w.dials_hz.size();
    if (p->plan.windows.size() > MAX_PLAN_WINDOWS || nch > MAX_PLAN_CHANNELS)
        return gale::ctl::error_reply("plan: more than " + std::to_string(MAX_PLAN_WINDOWS) + " windows or " +
                                      std::to_string(MAX_PLAN_CHANNELS) + " channels");
    // A different rate or bandwidth would reopen the radio: the sample count restarts and
    // the WWV counter fix with it. That is a restart's cost, so it is refused here.
    // A plan naming a service this scanner was not started with is refused by load_plan
    // (--services): no service is scanned without its own folders.
    if (p->plan.rate != view->rate || p->plan.bw_khz != view->bw_khz)
        return gale::ctl::error_reply("plan: rate or bw_khz differs from the plan in use; that needs a restart "
                                      "(and a WWV re-sync), so it is not done from here");
    const std::string base = std::string(rpath).substr(std::string(rpath).find_last_of('/') + 1);
    {
        std::lock_guard<std::mutex> lk(full_m);
        full_plan = std::make_shared<const Plan>(p->plan);
        full_name = base;
    }
    if (trim_active.load()) {
        p->plan = trimmed(p->plan);
        if (p->plan.windows.empty()) return gale::ctl::error_reply("plan: no channel left under the trim (trim off first)");
    }
    if (!build_channels(p->plan, p->chans, p->total, err)) return gale::ctl::error_reply("plan: " + err);
    p->view = make_view(p->plan, base);
    const size_t nw = p->plan.windows.size();
    bool held;
    {
        std::lock_guard<std::mutex> lk(c.m);
        c.next = std::move(p);
        c.switch_pending = true;
        held = c.pub.held.on || (c.hold_order && c.want.on);
    }
    c.pending.store(true, std::memory_order_release);
    std::fprintf(stderr, "ale-scan: control: plan %s loaded (%zu windows); switches after this visit\n",
                 base.c_str(), nw);
    return "{\"ok\":true,\"order\":" + gale::ctl::json_str("plan " + base) + ",\"plan\":" + gale::ctl::json_str(base) +
           ",\"windows\":" + std::to_string(nw) + ",\"releases_hold\":" + (held ? "true" : "false") + "}";
}

// ---- WWV CLOCK line (phoenix-wwv docs/WWV_LIVE.md "Clock") -----------------------
double json_num(const std::string& s, const char* key, bool& ok) {
    std::string k = std::string("\"") + key + "\"";
    size_t p = s.find(k);
    if (p == std::string::npos) { ok = false; return 0; }
    p = s.find(':', p + k.size());
    if (p == std::string::npos) { ok = false; return 0; }
    char* end = nullptr;
    double v = std::strtod(s.c_str() + p + 1, &end);
    if (end == s.c_str() + p + 1) ok = false;
    return v;
}

bool parse_clock_line(const std::string& line, ClockFix& f) {
    size_t p = line.find("CLOCK {");
    if (p == std::string::npos) return false;
    std::string js = line.substr(p + 6);
    if (js.find("\"confirmed\":true") == std::string::npos && js.find("\"confirmed\": true") == std::string::npos)
        return false;
    bool ok = true;
    ClockFix g;
    g.offset_s = json_num(js, "utc_minus_anchor_s", ok);
    g.sigma_ms = json_num(js, "sigma_ms", ok);
    g.t_unix = json_num(js, "t_unix", ok);
    bool okb = true;
    g.band_khz = static_cast<int>(json_num(js, "band_khz", okb));
    if (!ok) return false;
    g.valid = true;
    f = g;
    return true;
}

bool load_clock(const std::string& path, ClockFix& f) {
    std::ifstream in(path);
    std::string s((std::istreambuf_iterator<char>(in)), std::istreambuf_iterator<char>());
    if (s.empty()) return false;
    if (!parse_clock_line("CLOCK " + s, f)) return false;
    bool ok = true;
    double d = json_num(s, "drift_s_per_s", ok);
    if (ok) f.drift = d;
    bool okp = true;
    double ppm = json_num(s, "count_ppm", okp);
    if (okp && std::fabs(ppm) <= 5) f.count_ppm = ppm;  // the TCXO's rate error outlives a restart; the epoch does not
    return true;
}

// A new fix: estimate drift from the previous one when both are on the same band and
// far enough apart for the drift to stand out of the fit (sigma); otherwise keep the
// previous estimate. A step over 8 ms/h (2.2 ppm) is not a TCXO: one of the two fixes
// is off, and no drift is carried at all (clamping it kept a wrong +20 ms/h).
void update_drift(ClockFix& f, const ClockFix& prev) {
    f.drift = prev.valid ? prev.drift : 0;
    double dt = f.t_unix - prev.t_unix;
    if (prev.valid && prev.band_khz == f.band_khz && dt > 1800) {
        double d = (f.offset_s - prev.offset_s) / dt;
        const double lim = 0.008 / 3600;
        if (std::fabs(d) <= lim) {
            f.drift = d;
        } else {
            f.drift = 0;
            std::fprintf(stderr, "ale-scan: fixes disagree (%+.1f ms in %.1f h): no drift carried\n",
                         (f.offset_s - prev.offset_s) * 1e3, dt / 3600);
        }
    }
}

void save_clock(const std::string& path, const ClockFix& f) {
    std::string tmp = path + ".tmp";
    if (FILE* o = std::fopen(tmp.c_str(), "w")) {
        std::fprintf(o, "{\"confirmed\":true,\"utc_minus_anchor_s\":%.6f,\"sigma_ms\":%.1f,\"band_khz\":%d,\"t_unix\":%.3f,"
                        "\"drift_s_per_s\":%.3e,\"count_ppm\":%.4f}\n",
                     f.offset_s, f.sigma_ms, f.band_khz, f.t_unix, f.drift, f.count_ppm);
        std::fclose(o);
        std::rename(tmp.c_str(), path.c_str());
    }
}

std::mutex out_mtx;  // stdout
std::atomic<unsigned long long> words_printed{0};  // word lines printed on stdout (cat-audio's minute line)
gale::route::WordLedger ledger;  // every word printed: printed once, whichever engine or decoder had it first

// A stop signal arrived: the loop ends the visit in hand at its next block.
std::atomic<bool> stop_signal{false};
constexpr double STOP_DRAIN_S = 80;  // under systemd's default 90 s stop timeout

void on_stop_signal(int) { stop_signal.store(true); }

// Retune, riding through a refused retune. Seen on air at Har (2026-12-05, 2026-12-09): one
// USB write to the RSP2's GPIO expander failed while the API service programmed the gain for a
// new frequency (setGr: bridge_GpioExtWrite() Error, ProgramGr() Error), sdrplay_api_Update
// gave sdrplay_api_HwError, and the stream itself ran on. A refused retune is tried again after
// each of RETUNE_WAITS_S; false when the last try is refused as well (the radio is gone: the
// scanner exits and its launcher restarts the radio) or when a stop arrives while waiting.
constexpr double RETUNE_WAITS_S[] = {0.25, 0.5, 1, 2, 4};

bool tune_riding(gale::IqSource& src, double center_hz, std::string& err, int lna_extra = 0) {
    if (src.tune(center_hz, err, lna_extra)) return true;
    for (double wait : RETUNE_WAITS_S) {
        std::fprintf(stderr, "ale-scan: %s at %.3f MHz; trying again in %.2f s\n", err.c_str(), center_hz / 1e6,
                     wait);
        const auto until = std::chrono::steady_clock::now() + std::chrono::duration<double>(wait);
        while (std::chrono::steady_clock::now() < until) {
            if (stop_signal.load()) return false;
            std::this_thread::sleep_for(std::chrono::milliseconds(50));
        }
        err.clear();
        if (src.tune(center_hz, err, lna_extra)) {
            std::fprintf(stderr, "ale-scan: retune to %.3f MHz taken on the next try\n", center_hz / 1e6);
            return true;
        }
    }
    return false;
}
constexpr double WWV_MIN_SIDEBAND_DB = 10;  // 100 Hz sidebands over noise, per bin

// Carrier-to-noise density of WWV on one band, dB-Hz, from ~2 s of the stream.
// Tunes WWV-100 kHz (as the clock-sync block will), takes WWV down to 1 kS/s
// complex, and compares the carrier (strongest bin within +-25 Hz: radio TCXO
// error at 25 MHz) with the median noise 40..90 Hz either side (clear of the
// 100 Hz BCD subcarrier). Returns -999 if the band cannot be read.
// sideband_db (out): the 100 Hz BCD subcarrier's sidebands (+-100 Hz from the
// carrier) over the noise, dB. Real WWV has them; a spur or an unmodulated
// carrier does not, which is how 25 MHz read 55 dB-Hz with no WWV there.
double wwv_cn0(gale::IqSource& src, double rate, double band_hz, size_t block, double& sideband_db) {
    sideband_db = -999;
    std::string err;
    if (!src.tune(band_hz - 100e3, err)) return -999;
    gale::WwvDecimator dec(rate, 500000);
    gale::Nco nco(-100e3, 500000);
    gale::DecimFir f1(500e3, 10, 200, 50e3 - 200), f2(50e3, 10, 200, 5e3 - 200), f3(5e3, 5, 200, 800);
    const size_t N = 2048;  // 2.048 s at 1 kS/s: 0.49 Hz bins
    std::vector<gale::cf> x;
    std::vector<int16_t> d;
    std::vector<gale::cf> a, b, c, e;
    gale::IqBlock blk;
    size_t skip = static_cast<size_t>(rate * 0.3);  // filters and AGC-free settle
    while (x.size() < N) {
        if (!src.read(blk, block)) return -999;
        size_t n = blk.iq.size() / 2;
        if (skip >= n) { skip -= n; continue; }
        if (skip) { blk.iq.erase(blk.iq.begin(), blk.iq.begin() + 2 * skip); skip = 0; }
        d.clear();
        dec.process(blk.iq, d);
        a.resize(d.size() / 2);
        for (size_t i = 0; i < a.size(); ++i) a[i] = gale::cf(d[2 * i] / 32768.f, d[2 * i + 1] / 32768.f);
        nco.mix(a.data(), a.size());
        b.resize(a.size() / 10 + 2); b.resize(f1.process(a.data(), a.size(), b.data()));
        c.resize(b.size() / 10 + 2); c.resize(f2.process(b.data(), b.size(), c.data()));
        e.resize(c.size() / 5 + 2);  e.resize(f3.process(c.data(), c.size(), e.data()));
        x.insert(x.end(), e.begin(), e.end());
    }
    x.resize(N);
    for (size_t i = 0; i < N; ++i) x[i] *= static_cast<float>(0.5 - 0.5 * std::cos(2 * M_PI * i / (N - 1)));  // Hann
    auto bin_power = [&](int k) {
        double re = 0, im = 0;
        for (size_t i = 0; i < N; ++i) {
            double ph = -2 * M_PI * k * static_cast<double>(i) / N;
            re += x[i].real() * std::cos(ph) - x[i].imag() * std::sin(ph);
            im += x[i].real() * std::sin(ph) + x[i].imag() * std::cos(ph);
        }
        return re * re + im * im;
    };
    const double bin_hz = 1000.0 / N;
    int kc = static_cast<int>(25 / bin_hz);
    double carrier = 0;
    int kpk = 0;
    for (int k = -kc; k <= kc; ++k) {
        double pw = bin_power(k);
        if (pw > carrier) { carrier = pw; kpk = k; }
    }
    std::vector<double> noise;
    for (int k = static_cast<int>(40 / bin_hz); k <= static_cast<int>(90 / bin_hz); k += 2) {
        noise.push_back(bin_power(k));
        noise.push_back(bin_power(-k));
    }
    std::nth_element(noise.begin(), noise.begin() + noise.size() / 2, noise.end());
    double n0 = noise[noise.size() / 2] / bin_hz;  // per Hz (Hann's noise bandwidth cancels in the ratio)
    if (carrier <= 0 || n0 <= 0) return -999;
    int k100 = static_cast<int>(std::lround(100 / bin_hz));
    double sb = 0;
    for (int d = -2; d <= 2; ++d)
        sb = std::max(sb, std::min(bin_power(kpk + k100 + d), bin_power(kpk - k100 + d)));
    sideband_db = 10 * std::log10(sb / (n0 * bin_hz) + 1e-30);
    return 10 * std::log10(carrier / n0);
}

// ---- connection to an ale-engine -------------------------------------------------
//
// The link comes and goes: the engine host restarts its service, or the ssh tunnel
// accepts a connection the far end then closes. The scanner decodes here while the
// link is down and tries the engine again with backoff (5 s doubling to 60 s), in a
// thread of its own so a slow connect never stalls the radio. A connection counts only
// when the engine answers a probe (END for visit 0, which every engine ACKs). A visit
// decoded here goes back to the engine as soon as it answers, even in the middle of a
// long held visit: the rest of it is sent from a few seconds before that point
// (RESUME_LOOKBACK, a lead-in for the engine's decoders), and its words from before the
// point that the decoders here have covered are not printed (resume_cut, heard).
//
// Nothing is lost or doubled across a loss: the audio of a visit the engine has not
// finished is kept from a few seconds before its last ACK, and on a loss it is decoded
// here again. Words the engine has already sent are not printed again (same channel,
// within half a word), nor are words well inside the audio it had acknowledged.
// A VISIT frame's payload (engine_proto.h). resume and base go only to an engine with
// FEAT_RESUME (with_resume).
struct ChanPlace {
    double dial_hz;
    uint32_t decim;
    double delay_in;
};
std::vector<uint8_t> visit_payload(uint32_t id, size_t window, double rate, double t0, bool gap, const ClockFix& clk,
                                   const std::vector<ChanPlace>& ch, bool with_resume, bool resume, uint64_t base) {
    gale::proto::Out o;
    o.put<uint32_t>(id);
    o.put<uint32_t>(static_cast<uint32_t>(window));
    o.put<double>(rate);
    o.put<double>(t0);
    o.put<uint8_t>(gap);
    o.put<uint8_t>(clk.valid);
    o.put<double>(clk.offset_s);
    o.put<double>(clk.sigma_ms);
    o.put<double>(clk.t_unix);
    o.put<uint32_t>(static_cast<uint32_t>(ch.size()));
    for (auto& c : ch) {
        o.put<double>(c.dial_hz);
        o.put<uint32_t>(c.decim);
        o.put<double>(c.delay_in);
    }
    if (with_resume) {
        o.put<uint8_t>(resume);
        o.put<uint64_t>(base);
    }
    return o.b;
}
std::vector<ChanPlace> chan_places(const std::vector<std::unique_ptr<gale::Channel>>& chans) {
    std::vector<ChanPlace> v;
    for (auto& c : chans) v.push_back({c->dial_hz(), c->decimation(), c->delay_in()});
    return v;
}
std::vector<uint8_t> audio_payload(uint32_t id, const std::vector<std::vector<int16_t>>& per_ch, size_t from, size_t n,
                                   bool gap, bool backfill) {
    gale::proto::Out o;
    o.b.reserve(9 + per_ch.size() * n * 2);
    o.put<uint32_t>(id);
    o.put<uint32_t>(static_cast<uint32_t>(n));
    o.put<uint8_t>(static_cast<uint8_t>((gap ? gale::proto::AUDIO_GAP : 0) | (backfill ? gale::proto::AUDIO_BACKFILL : 0)));
    for (auto& a : per_ch) o.bytes(a.data() + from, n * 2);
    return o.b;
}

class Engine {
public:
    // Unfinished visit: what a local decoder needs to take it over.
    struct Chunk {
        uint64_t start;  // audio sample (8 kHz) of this visit
        std::vector<std::vector<int16_t>> per_ch;
    };
    struct Open {
        uint32_t id = 0;
        bool ended = false;  // END sent; the engine still owes the last words
        uint64_t base = 0;   // audio sample of the visit the engine's audio starts at (resumed: > 0)
        uint64_t acked = 0;  // audio samples the engine has acknowledged (counted from the visit's start)
        uint64_t sent_to = 0;  // audio samples sent (counted from the visit's start)
        std::vector<gale::WordPlace> places;
        ClockFix clk;
        std::deque<Chunk> chunks;
        uint64_t held = 0;  // samples per channel in chunks
    };

    // overflow: the big brain that takes the station's overflow (its log lines differ from
    // the station engine's, which the operator screens read).
    Engine(std::string addr, std::vector<double> offsets, unsigned max_fec, bool overflow = false)
        : addr_(std::move(addr)), offsets_(std::move(offsets)), max_fec_(max_fec), overflow_(overflow) {}
    ~Engine() { drop(); }

    // Results coming back (FILE frames): sink(payload, ack) sets ack to send back. Set before start().
    void file_sink(std::function<void(const std::vector<uint8_t>&, std::vector<uint8_t>&)> sink) {
        sink_ = std::move(sink);
        fe_features_ = sink_ ? static_cast<uint32_t>(gale::proto::FEAT_FILES) : 0u;
    }
    const std::string& addr() const { return addr_; }
    // Backlog: audio sent and not yet acknowledged, over every visit not finished, seconds.
    double lag_s() const {
        std::lock_guard<std::mutex> lk(m_);
        uint64_t n = 0;
        for (auto& o : opens_) n += o.sent_to > o.acked ? o.sent_to - o.acked : 0;
        return static_cast<double>(n) / gale::AUDIO_RATE;
    }

    bool up() const { return fd_ >= 0 && !dead_; }
    // The connection broke and lose() has not been called yet.
    bool lost() const { return fd_ >= 0 && dead_; }

    // At start: one attempt, waited for.
    void start() {
        att_ = std::make_shared<Attempt>();
        attempt(*att_, addr_, offsets_, max_fec_, fe_features_);
        settle();
    }

    // Between visits: install an attempt that has finished, start one when down and due.
    // Call lose() first when lost() is true.
    void poll() {
        if (att_) {
            if (!att_->done) return;
            settle();
        }
        if (fd_ >= 0 || std::chrono::steady_clock::now() < next_try_) return;
        // Detached, with its own state: a connect to a host that is down can take minutes,
        // and must hold up neither the radio nor the exit.
        att_ = std::make_shared<Attempt>();
        std::thread([a = att_, addr = addr_, off = offsets_, fec = max_fec_, fe = fe_features_] {
            attempt(*a, addr, off, fec, fe);
        }).detach();
    }

    // The link broke: close it, schedule the next try, and hand back every visit the
    // engine has not finished (oldest first), for decoding here.
    std::vector<Open> lose() {
        drop();
        backoff_s_ = 5;
        next_try_ = std::chrono::steady_clock::now() + std::chrono::seconds(backoff_s_);
        backoff_s_ = 10;
        if (overflow_)
            std::fprintf(stderr, "ale-scan: route: overflow engine %s: connection lost; its visits go to the station, "
                                 "next try in 5 s\n", addr_.c_str());
        else
            std::fprintf(stderr, "ale-scan: engine %s: connection lost; decoding here, next try in 5 s\n", addr_.c_str());
        std::lock_guard<std::mutex> lk(m_);
        std::vector<Open> v(std::make_move_iterator(opens_.begin()), std::make_move_iterator(opens_.end()));
        opens_.clear();
        return v;
    }

    // Has the engine sent a word on this channel within half a word of this time?
    bool delivered(double khz, double unix_s) const {
        std::lock_guard<std::mutex> lk(m_);
        const double slot = gale::WORD_SAMPLES / 2.0 / gale::AUDIO_RATE;
        for (auto& w : words_)
            if (std::fabs(w.first - khz) < 0.0005 && std::fabs(w.second - unix_s) < slot) return true;
        return false;
    }

    // A word printed here, while an engine is configured: the engine may decode it again
    // when a visit goes back to it with some overlap.
    void heard(double khz, double unix_s) {
        std::lock_guard<std::mutex> lk(m_);
        here_.emplace_back(khz, unix_s);
        while (here_.size() > 4096) here_.pop_front();
    }

    // A visit goes back to the engine with its audio from from_s: the decoders here have
    // printed every word of it that starts before unix_s, so the engine's words in
    // [from_s, unix_s) are dropped (its lead-in). Words of other visits the engine is still
    // working through (it may trail, with routing) are not in that span and still print.
    void resume_cut(double from_s, double unix_s) {
        std::lock_guard<std::mutex> lk(m_);
        cuts_.emplace_back(from_s, unix_s);
        while (cuts_.size() > 64) cuts_.pop_front();
    }

    // keep: hold this visit's audio for a takeover (not for the WWV block's long visit).
    // base: the audio sample of the visit the engine starts at, when a visit decoded here
    // goes back to it; t0 is then the time of that sample.
    // resume: the visit comes back after a link loss (an engine with FEAT_RESUME then
    // carries on its captures).
    bool visit(uint32_t id, size_t window, double rate, double t0, bool gap, const ClockFix& clk,
               const std::vector<std::unique_ptr<gale::Channel>>& chans, bool keep = true, uint64_t base = 0,
               bool resume = false) {
        {
            std::lock_guard<std::mutex> lk(m_);
            visit_ = id;
            acked_ = 0;
            last_act_ = -1;
            sent_ = 0;
            if (keep) {
                Open o;
                o.id = id;
                o.base = base;
                o.acked = base;
                o.sent_to = base;
                o.clk = clk;
                // Held places count from the visit's start, as a takeover does.
                for (auto& c : chans)
                    o.places.push_back({c->dial_hz(), window, t0 - static_cast<double>(base) * c->decimation() / rate,
                                        rate, c->decimation(), c->delay_in(), gap});
                opens_.push_back(std::move(o));
            }
        }
        return send(gale::proto::VISIT, visit_payload(id, window, rate, t0, gap, clk, chan_places(chans), can_resume(),
                                                      resume, base));
    }

    // What the engine said it understands (gale::proto::Feature bits; 0: VERSION 1 only).
    bool can_loss() const { return features_ & gale::proto::FEAT_LOSS; }
    bool can_resume() const { return features_ & gale::proto::FEAT_RESUME; }

    // n audio samples per channel lost here (kind gale::proto::LossKind). Skipped ones are
    // kept (as zeros) for a takeover, so its timeline runs on; to an engine without
    // FEAT_LOSS they go as zero audio, so its timeline runs on too.
    bool loss(uint32_t id, size_t n, uint8_t kind, size_t nch, bool gap) {
        if (kind != gale::proto::LOSS_SKIPPED) {
            if (!can_loss()) return up();
            gale::proto::Out o;
            o.put<uint32_t>(id);
            o.put<uint32_t>(static_cast<uint32_t>(n));
            o.put<uint8_t>(kind);
            return send(gale::proto::LOSS, o.b);
        }
        std::vector<std::vector<int16_t>> z(nch, std::vector<int16_t>(n, 0));
        if (!can_loss()) return audio(id, z, n, gap);
        keep(id, z, n, gap);
        gale::proto::Out o;
        o.put<uint32_t>(id);
        o.put<uint32_t>(static_cast<uint32_t>(n));
        o.put<uint8_t>(kind);
        if (!send(gale::proto::LOSS, o.b)) return false;
        if (id == visit_) sent_ += n;
        return true;
    }

    // The audio is kept before it is sent, so a block the link fails on is decoded here.
    // backfill: audio the engine missed during a link loss, for its captures only.
    bool audio(uint32_t id, const std::vector<std::vector<int16_t>>& per_ch, size_t n, bool gap, bool backfill = false) {
        keep(id, per_ch, n, gap);
        gale::proto::Out o;
        o.b.reserve(9 + per_ch.size() * n * 2);
        o.put<uint32_t>(id);
        o.put<uint32_t>(static_cast<uint32_t>(n));
        o.put<uint8_t>(static_cast<uint8_t>((gap ? gale::proto::AUDIO_GAP : 0) | (backfill ? gale::proto::AUDIO_BACKFILL : 0)));
        for (auto& a : per_ch) o.bytes(a.data(), n * 2);
        if (!send(gale::proto::AUDIO, o.b)) return false;
        if (id == visit_) sent_ += n;
        return true;
    }

private:
    void keep(uint32_t id, const std::vector<std::vector<int16_t>>& per_ch, size_t n, bool gap) {
        {
            std::lock_guard<std::mutex> lk(m_);
            if (Open* o = find(id)) {
                Chunk c;
                c.start = o->chunks.empty() ? o->base : o->chunks.back().start + o->chunks.back().per_ch[0].size();
                for (auto& a : per_ch) c.per_ch.emplace_back(a.begin(), a.begin() + static_cast<long>(n));
                if (gap) for (auto& p : o->places) p.gap = true;
                if (!c.per_ch.empty()) {
                    o->sent_to = c.start + n;
                    o->chunks.push_back(std::move(c));
                    o->held += n;
                    while (o->held > MAX_HELD && o->chunks.size() > 1) {
                        o->held -= o->chunks.front().per_ch[0].size();
                        o->chunks.pop_front();
                    }
                }
            }
        }
    }

public:

    // The last visit opened and the audio samples per channel sent in it.
    uint32_t last_visit() const { return visit_; }
    uint64_t sent() const { return sent_; }

    // Every visit is finished (its END acknowledged): close our side for writing and read
    // on to the engine's own close, at most timeout_s, so that neither side closes with
    // data unread. A close over unread data resets the connection, and a reset throws
    // away whatever the receiver has not read yet.
    void finish(double timeout_s) {
        if (!up()) return;
        ::shutdown(fd_, SHUT_WR);
        {
            std::unique_lock<std::mutex> lk(m_);
            cv_.wait_for(lk, std::chrono::duration<double>(timeout_s), [&] { return dead_.load(); });
        }
        drop();  // closed on purpose: not a loss
    }

    bool status(const std::string& json) {
        return send(gale::proto::STATUS, std::vector<uint8_t>(json.begin(), json.end()));
    }

    bool record(uint32_t id, const std::vector<std::pair<uint32_t, std::string>>& chans) {
        gale::proto::Out o;
        o.put<uint32_t>(id);
        o.put<uint32_t>(static_cast<uint32_t>(chans.size()));
        for (auto& [c, label] : chans) {
            o.put<uint32_t>(c);
            o.put<uint8_t>(static_cast<uint8_t>(std::min<size_t>(label.size(), 255)));
            o.bytes(label.data(), std::min<size_t>(label.size(), 255));
        }
        return send(gale::proto::RECORD, o.b);
    }

    bool end(uint32_t id) {
        {
            std::lock_guard<std::mutex> lk(m_);
            if (Open* o = find(id)) o->ended = true;
        }
        gale::proto::Out o;
        o.put<uint32_t>(id);
        return send(gale::proto::END, o.b);
    }

    // Wait until the engine has processed `samples` audio samples of this visit
    // (or timeout). Returns acked samples and the last activity sample (-1: none).
    void progress(uint64_t samples, double timeout_s, uint64_t& acked, int64_t& last_act) {
        std::unique_lock<std::mutex> lk(m_);
        cv_.wait_for(lk, std::chrono::duration<double>(timeout_s), [&] { return acked_ >= samples || dead_; });
        acked = acked_;
        last_act = last_act_;
    }

private:
    static constexpr uint64_t LOOKBACK = 4 * gale::AUDIO_RATE;  // kept before the last ACK
    static constexpr uint64_t MAX_HELD = 120 * gale::AUDIO_RATE;
    static constexpr double SEND_TIMEOUT_S = 1.0;  // under the radio's 2 s of stored samples

    Open* find(uint32_t id) {
        for (auto& o : opens_)
            if (o.id == id) return &o;
        return nullptr;
    }

    struct Attempt {
        std::atomic<bool> done{false};
        int fd = -1;
        uint32_t features = 0;
        std::string err;
    };

    // Connect, say hello and wait for the probe's ACK.
    static void attempt(Attempt& a, const std::string& addr, const std::vector<double>& offsets, unsigned max_fec,
                        uint32_t fe_features) {
        std::string err;
        int fd = gale::proto::connect_tcp(addr, err);
        if (fd >= 0) {
            gale::proto::Out h;
            h.put<uint32_t>(gale::proto::VERSION);
            h.put<uint32_t>(max_fec);
            h.put<uint32_t>(static_cast<uint32_t>(offsets.size()));
            for (double d : offsets) h.put<double>(d);
            if (fe_features) h.put<uint32_t>(fe_features);
            gale::proto::Out e;
            e.put<uint32_t>(0);
            timeval tv{5, 0};
            setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof tv);
            uint32_t type = 0;
            std::vector<uint8_t> payload;
            if (!gale::proto::send_frame(fd, gale::proto::HELLO, h.b) || !gale::proto::send_frame(fd, gale::proto::END, e.b)) {
                err = "hello failed";
            } else if (!probe_ack(fd, type, payload)) {
                err = "no answer (link up, engine not there)";
            } else {
                gale::proto::In in{payload.data(), payload.size()};
                in.get<uint32_t>();
                in.get<uint64_t>();
                in.get<int64_t>();
                if (in.ok && in.left >= 4) a.features = in.get<uint32_t>();
                tv = {0, 0};
                setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof tv);
                a.fd = fd;
                a.done = true;
                return;
            }
            ::close(fd);
        }
        a.err = err;
        a.done = true;
    }

    // The probe's ACK. Results an engine sends first (FILE frames) are skipped: unacknowledged,
    // they come again.
    static bool probe_ack(int fd, uint32_t& type, std::vector<uint8_t>& payload) {
        for (int i = 0; i < 1000; ++i) {
            if (!gale::proto::recv_frame(fd, type, payload)) return false;
            if (type == gale::proto::ACK) return true;
        }
        return false;
    }

    // Take the finished attempt's result.
    void settle() {
        std::shared_ptr<Attempt> a = std::move(att_);
        if (a->fd >= 0) {
            fd_ = a->fd;
            features_ = a->features;
            dead_ = false;
            reader_ = std::thread([this] { read_loop(); });
            if (overflow_)
                std::fprintf(stderr, "ale-scan: route: overflow engine %s is up%s\n", addr_.c_str(), ever_ ? " again" : "");
            else
                std::fprintf(stderr, "ale-scan: decoding on engine %s%s\n", addr_.c_str(), ever_ ? " again" : "");
            ever_ = true;
            backoff_s_ = 5;
        } else {
            next_try_ = std::chrono::steady_clock::now() + std::chrono::seconds(backoff_s_);
            if (overflow_) {
                if (a->err != said_err_)  // said once per cause: the overflow engine may be away for long
                    std::fprintf(stderr, "ale-scan: route: overflow engine %s: %s; next try in %d s\n", addr_.c_str(),
                                 a->err.c_str(), backoff_s_);
                said_err_ = a->err;
            } else {
                std::fprintf(stderr, "ale-scan: engine %s: %s; decoding here, next try in %d s\n", addr_.c_str(),
                             a->err.c_str(), backoff_s_);
            }
            backoff_s_ = std::min(backoff_s_ * 2, 60);
        }
    }

    // A frame that cannot be sent whole in SEND_TIMEOUT_S breaks the link. The engine is
    // reached through an ssh forward, which goes on taking data into its own window when
    // the network stalls: a local send waits only once that is full, so the link has been
    // dead for a while by then. Without a limit, the send held the reader until the radio's
    // queue skipped (a WWV block ended on it, 2026-11-23). One deadline for the whole
    // frame: a timeout per send() let partial sends add up to twice the limit.
    bool send(uint32_t type, const std::vector<uint8_t>& b) {
        std::lock_guard<std::mutex> sl(send_m_);  // the reader sends FILE_ACKs
        if (!up()) return false;
        const uint32_t h[3] = {gale::proto::MAGIC, type, static_cast<uint32_t>(b.size())};
        const auto by = std::chrono::steady_clock::now()
                        + std::chrono::milliseconds(static_cast<int>(SEND_TIMEOUT_S * 1000));
        if (!send_by(reinterpret_cast<const char*>(h), sizeof h, by)
            || (!b.empty() && !send_by(reinterpret_cast<const char*>(b.data()), b.size(), by))) {
            dead_ = true;
            return false;
        }
        return true;
    }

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

    static double field(const std::string& j, const char* key) {
        auto p = j.find(key);
        return p == std::string::npos ? -1 : std::atof(j.c_str() + p + std::strlen(key));
    }

    void read_loop() {
        std::vector<uint8_t> payload;
        uint32_t type;
        while (gale::proto::recv_frame(fd_, type, payload)) {
            if (type == gale::proto::WORD) {
                std::string j(payload.begin(), payload.end());
                {
                    std::lock_guard<std::mutex> lk(m_);
                    const double khz = field(j, "\"khz\":"), u = field(j, "\"unix\":");
                    // Covered here already (a resumed visit's lead-in): not printed again.
                    bool cut = false;
                    for (auto& c : cuts_) cut = cut || (u >= c.first && u < c.second);
                    if (cut) continue;
                    const double slot = gale::WORD_SAMPLES / 2.0 / gale::AUDIO_RATE;
                    auto h = std::find_if(here_.begin(), here_.end(), [&](const std::pair<double, double>& w) {
                        return std::fabs(w.first - khz) < 0.0005 && std::fabs(w.second - u) < slot;
                    });
                    if (h != here_.end()) {
                        here_.erase(h);
                        continue;
                    }
                    // Printed by the engine: delivered() tells the decoders here. Only those:
                    // the decode thread can finish a visit after the engine's lead-in words
                    // arrive, and a word cut from the lead-in is the decoders' here to print.
                    words_.emplace_back(khz, u);
                    while (words_.size() > 4096) words_.pop_front();
                    if (!ledger.claim(khz, u)) continue;  // printed already (another engine, a takeover here)
                }
                const std::string line = with_service(std::string(payload.begin(), payload.end()));
                note_cue(line);
                std::lock_guard<std::mutex> lk(out_mtx);
                std::fwrite(line.data(), 1, line.size(), stdout);
                std::fputc('\n', stdout);
                std::fflush(stdout);
                ++words_printed;
            } else if (type == gale::proto::FILE) {
                std::vector<uint8_t> ack;
                if (sink_) sink_(payload, ack);
                if (!ack.empty()) send(gale::proto::FILE_ACK, ack);
            } else if (type == gale::proto::ACK) {
                gale::proto::In in{payload.data(), payload.size()};
                uint32_t id = in.get<uint32_t>();
                uint64_t done = in.get<uint64_t>();
                if (done == gale::proto::ACK_REFUSED) continue;  // the link closes next: a loss, as any
                int64_t last = in.get<int64_t>();
                std::lock_guard<std::mutex> lk(m_);
                if (id == visit_) { acked_ = done; last_act_ = last; }
                for (auto it = opens_.begin(); it != opens_.end(); ++it) {
                    if (it->id != id) continue;
                    if (done == UINT64_MAX) { opens_.erase(it); break; }  // every word sent
                    it->acked = it->base + done;
                    while (it->chunks.size() > 1) {
                        auto& c = it->chunks.front();
                        if (c.start + c.per_ch[0].size() + LOOKBACK > it->acked) break;
                        it->held -= c.per_ch[0].size();
                        it->chunks.pop_front();
                    }
                    break;
                }
                cv_.notify_all();
            }
        }
        std::lock_guard<std::mutex> lk(m_);
        dead_ = true;
        cv_.notify_all();
    }

    void drop() {
        if (fd_ >= 0) ::shutdown(fd_, SHUT_RDWR);
        if (reader_.joinable()) reader_.join();
        if (fd_ >= 0) ::close(fd_);
        fd_ = -1;
    }

    std::string addr_;
    std::vector<double> offsets_;
    unsigned max_fec_;
    bool overflow_ = false;
    std::string said_err_;
    std::function<void(const std::vector<uint8_t>&, std::vector<uint8_t>&)> sink_;
    uint32_t fe_features_ = 0;
    std::mutex send_m_;
    int fd_ = -1;
    std::atomic<bool> dead_{false};
    std::thread reader_;
    mutable std::mutex m_;
    std::condition_variable cv_;
    uint32_t visit_ = 0;
    uint64_t acked_ = 0;
    int64_t last_act_ = -1;
    uint64_t sent_ = 0;  // audio samples per channel sent in visit_ (the main thread's)
    std::deque<Open> opens_;
    std::deque<std::pair<double, double>> words_;  // khz, unix of words the engine sent
    std::deque<std::pair<double, double>> here_;   // khz, unix of words printed here
    std::deque<std::pair<double, double>> cuts_;  // [from, to) of engine words covered here (resume_cut)
    std::shared_ptr<Attempt> att_;  // the reconnect attempt in flight, one at a time
    int backoff_s_ = 5;
    bool ever_ = false;
    uint32_t features_ = 0;
    std::chrono::steady_clock::time_point next_try_{};
};

// --local-pace: local decoding takes at least n / (AUDIO_RATE * F) s per channel push (test).
double local_pace = 0;
void pace_local(size_t n) {
    if (local_pace > 0)
        std::this_thread::sleep_for(std::chrono::duration<double>(static_cast<double>(n) / gale::AUDIO_RATE / local_pace));
}

// Local decoders for one visit's channels. base: audio sample of this visit at which
// they start (a takeover from the engine starts inside the visit). With a takeover
// (eng set), a word the engine already sent, or one well inside the audio it had
// acknowledged (acked), is not printed again. note: told of every word printed.
// The stage-1 scan squelch's margin, dB above the learned noise floor; negative: off, the default
// (--scan-squelch; docs/cat-hamlib.md, "Scan squelch": measured on the receiver's own audio).
double g_scan_squelch_db = -1;

std::vector<std::unique_ptr<gale::AleReceiver>> local_rx(const std::vector<double>& offsets, unsigned max_fec,
                                                        std::vector<gale::WordPlace>& places, const ClockFix& clk,
                                                        uint64_t base, const Engine* eng, uint64_t acked,
                                                        Engine* note = nullptr,
                                                        const std::function<void(double, double)>* tell = nullptr) {
    std::vector<std::unique_ptr<gale::AleReceiver>> rx;
    for (auto& place : places) {
        gale::WordPlace* pp = &place;
        const ClockFix* cp = &clk;
        rx.push_back(std::make_unique<gale::AleReceiver>(
            offsets, max_fec, [pp, cp, base, eng, acked, note, tell](const ale::ALEWord& word, uint64_t s8, double off) {
                const uint64_t s = s8 + base;
                std::string j = gale::word_json(word, s, off, *pp, *cp, "local");
                if (eng) {
                    // The engine printed a word once it ended a word's length before its ACK.
                    const uint64_t done_by = s + gale::FreqShift::DELAY + gale::WORD_SAMPLES + gale::WORD_SAMPLES / 2;
                    if (done_by <= acked) return;
                    auto u = j.find("\"unix\":");
                    if (u != std::string::npos && eng->delivered(pp->dial_hz / 1e3, std::atof(j.c_str() + u + 7))) return;
                }
                {
                    auto u = j.find("\"unix\":");
                    if (u != std::string::npos && !ledger.claim(pp->dial_hz / 1e3, std::atof(j.c_str() + u + 7))) return;
                    // A spooled visit: the word is noted in its job, so the drain never prints it again.
                    if (u != std::string::npos && tell && *tell) (*tell)(pp->dial_hz / 1e3, std::atof(j.c_str() + u + 7));
                }
                if (note) {
                    auto u = j.find("\"unix\":");
                    if (u != std::string::npos) note->heard(pp->dial_hz / 1e3, std::atof(j.c_str() + u + 7));
                }
                const std::string line = with_service(j);
                note_cue(line);
                std::lock_guard<std::mutex> lk(out_mtx);
                std::printf("%s\n", line.c_str());
                std::fflush(stdout);
                ++words_printed;
            }));
        rx.back()->set_scan_squelch(g_scan_squelch_db);
    }
    return rx;
}

// ---- local decoding, on a thread of its own ---------------------------------------
//
// Nothing slow runs on the loop that drains the radio: it channelizes and hands audio on.
// Every local decode (a visit decoded here, and a takeover of what the engine had not
// finished) runs here, in order, on a pool of its own. On Gangleri, 2026-11-25, a takeover
// decoded in the radio loop stalled the reader for tens of seconds at each engine link
// loss: the radio's queue turned its samples into zero fill and skipped past its bound.

// One visit's local decoders, with what their words need: owned here, because the decode
// thread may still be working on them after the visit has ended.
struct LocalSet {
    std::vector<gale::WordPlace> places;
    ClockFix clk;
    std::vector<std::unique_ptr<gale::AleReceiver>> rx;
    uint64_t base = 0;                  // audio sample of the visit the decoders start at
    std::atomic<int64_t> last_act{-1};  // audio sample of the visit of the last ALE activity (-1: none)
    std::atomic<int64_t> last_sync{-1};  // of the last word sync: a valid word, or a branch locked (-1: none)
    std::atomic<uint64_t> decoded{0};   // audio sample of the visit the decoders have got to
    std::function<void(double, double)> tell;  // told of each word printed (a spooled visit: its job)
};

class LocalDecoder {
public:
    // The radio's loop's priority: the CPU is shared as it was when decoding ran on that
    // loop's own pool (a lower one starved the decoders behind other load, and the window
    // decisions wait for them).
    static constexpr int NICE = 0;
    explicit LocalDecoder(unsigned threads) : pool_(threads, NICE), th_([this] {
        gale::Pool::lower_priority(NICE);
        run();
    }) {}
    ~LocalDecoder() { stop(); }

    // Audio for a set's decoders: m samples of each channel, copied.
    void post_audio(const std::shared_ptr<LocalSet>& set, const std::vector<std::vector<int16_t>>& audio, size_t m, size_t fill = 0) {
        auto a = std::make_shared<std::vector<std::vector<int16_t>>>();
        for (size_t c = 0; c < set->rx.size(); ++c) a->emplace_back(audio[c].begin(), audio[c].begin() + static_cast<long>(m));
        post([set, a, fill](gale::Pool& pool) { push(*set, *a, pool, fill); }, m);
    }
    // n samples lost: zeros, so the decoders' count (their words' times) runs on.
    void post_zeros(const std::shared_ptr<LocalSet>& set, size_t n) {
        auto a = std::make_shared<std::vector<std::vector<int16_t>>>(set->rx.size(), std::vector<int16_t>(n, 0));
        post([set, a, n](gale::Pool& pool) { push(*set, *a, pool, n); }, n);
    }
    // Held chunks of a takeover, in order.
    void post_chunks(const std::shared_ptr<LocalSet>& set, std::shared_ptr<std::deque<Engine::Chunk>> chunks) {
        size_t n = 0;
        for (auto& ch : *chunks) n += ch.per_ch.empty() ? 0 : ch.per_ch[0].size();
        post([set, chunks](gale::Pool& pool) {
            for (auto& ch : *chunks) push(*set, ch.per_ch, pool);
        }, n);
    }
    // The set's last words; it is freed after.
    void post_finish(const std::shared_ptr<LocalSet>& set) {
        if (!set) return;
        post([set](gale::Pool&) { for (auto& r : set->rx) r->finish(); }, 0);
    }
    // The set's places are marked: the visit had a timeline restart.
    void post_gap(const std::shared_ptr<LocalSet>& set) {
        post([set](gale::Pool&) { for (auto& p : set->places) p.gap = true; }, 0);
    }
    // Audio queued here and not yet decoded, seconds.
    double behind_s() const {
        std::lock_guard<std::mutex> lk(m_);
        return static_cast<double>(queued_) / gale::AUDIO_RATE;
    }
    // idle(), for a wait_for predicate (called with the lock held).
    bool idle_locked() const { return q_.empty() && !busy_; }
    // Nothing queued and nothing running.
    bool idle() const {
        std::lock_guard<std::mutex> lk(m_);
        return q_.empty() && !busy_;
    }
    // Hold the queue (a WWV block: the clock comes first on a small CPU).
    void pause(bool on) {
        {
            std::lock_guard<std::mutex> lk(m_);
            paused_ = on;
        }
        cv_.notify_all();
    }
    // Wait until pred holds (checked after each job) or timeout_s passes. True if it holds.
    bool wait_for(const std::function<bool()>& pred, double timeout_s) {
        std::unique_lock<std::mutex> lk(m_);
        return done_cv_.wait_for(lk, std::chrono::duration<double>(timeout_s), pred);
    }
    // Wait until everything queued is decoded (at exit).
    void drain() {
        pause(false);
        std::unique_lock<std::mutex> lk(m_);
        done_cv_.wait(lk, [&] { return q_.empty() && !busy_; });
    }
    void stop() {
        {
            std::lock_guard<std::mutex> lk(m_);
            if (stop_) return;
            stop_ = true;
        }
        cv_.notify_all();
        if (th_.joinable()) th_.join();
    }

private:
    struct Job {
        std::function<void(gale::Pool&)> f;
        size_t samples;
    };
    static void push(LocalSet& set, const std::vector<std::vector<int16_t>>& a, gale::Pool& pool,
                     size_t fill = 0) {
        std::vector<std::function<void()>> tasks;
        for (size_t c = 0; c < set.rx.size() && c < a.size(); ++c) {
            gale::AleReceiver* r = set.rx[c].get();
            const std::vector<int16_t>* x = &a[c];
            tasks.push_back([r, x, fill] {
                if (fill) r->mark_input_loss(fill);
                r->push(x->data(), static_cast<uint32_t>(x->size()));
                pace_local(x->size());
            });
        }
        pool.run(tasks);
        int64_t last = set.last_act.load();
        for (auto& r : set.rx) {
            uint64_t s8;
            if (r->last_activity(s8)) last = std::max<int64_t>(last, static_cast<int64_t>(set.base + s8));
        }
        set.last_act.store(last);
        int64_t sync = set.last_sync.load();
        for (auto& r : set.rx) {
            uint64_t s8;
            if (r->last_sync(s8)) sync = std::max<int64_t>(sync, static_cast<int64_t>(set.base + s8));
        }
        set.last_sync.store(sync);
        if (!a.empty()) set.decoded.store(std::max(set.decoded.load(), set.base) + a[0].size());
    }
    void post(std::function<void(gale::Pool&)> f, size_t samples) {
        {
            std::lock_guard<std::mutex> lk(m_);
            q_.push_back({std::move(f), samples});
            queued_ += samples;
            // Audio waits here rather than in the radio's queue; say so once a minute when
            // the decoders here trail far behind (they catch up when the engine is back).
            const double behind = static_cast<double>(queued_) / gale::AUDIO_RATE;
            const auto now = std::chrono::steady_clock::now();
            if (behind > 60 && now - said_ > std::chrono::seconds(60)) {
                said_ = now;
                std::fprintf(stderr, "ale-scan: local decoding %.0f s behind (the radio is not held up by it)\n", behind);
            }
        }
        cv_.notify_all();
    }
    void run() {
        for (;;) {
            Job j;
            {
                std::unique_lock<std::mutex> lk(m_);
                cv_.wait(lk, [&] { return stop_ || (!paused_ && !q_.empty()); });
                if (stop_ && (q_.empty() || paused_)) return;
                j = std::move(q_.front());
                q_.pop_front();
                busy_ = true;
            }
            j.f(pool_);
            j.f = nullptr;  // frees a finished set here, not on the radio's thread
            {
                std::lock_guard<std::mutex> lk(m_);
                busy_ = false;
                queued_ -= j.samples;
            }
            done_cv_.notify_all();
        }
    }
    gale::Pool pool_;
    mutable std::mutex m_;
    std::condition_variable cv_, done_cv_;
    std::deque<Job> q_;
    size_t queued_ = 0;
    bool busy_ = false, paused_ = false, stop_ = false;
    std::chrono::steady_clock::time_point said_{};
    std::thread th_;
};

// Publish outside the scan loop so filesystem writes cannot delay receive.
class LagPublisher {
public:
    LagPublisher(const char* path, std::function<double()> backlog) {
        if (path) worker_ = std::thread([this, path, backlog] {
            bool reported = false;
            std::unique_lock<std::mutex> lock(mutex_);
            do {
                lock.unlock();
                const bool ok = write(path, backlog());
                if (!ok && !reported) std::fprintf(stderr, "ale-scan: cannot publish decode lag\n");
                reported = !ok;
                lock.lock();
            } while (!wake_.wait_for(lock, std::chrono::seconds(2), [this] { return stop_; }));
        });
    }

    ~LagPublisher() {
        if (!worker_.joinable()) return;
        {
            std::lock_guard<std::mutex> lock(mutex_);
            stop_ = true;
        }
        wake_.notify_one();
        worker_.join();
    }

private:
    static bool write(const char* path, double seconds) {
        std::string temp = std::string(path) + ".XXXXXX";
        const int fd = mkstemp(temp.data());
        if (fd < 0) return false;
        FILE* stream = fdopen(fd, "w");
        if (stream) {
            const bool written = std::fprintf(stream, "{\"t\":%.3f,\"lag_s\":%.6f}\n",
                                              now_unix(), seconds) > 0;
            const bool closed = std::fclose(stream) == 0;
            if (written && closed && std::rename(temp.c_str(), path) == 0) return true;
        } else {
            close(fd);
        }
        unlink(temp.c_str());
        return false;
    }

    std::mutex mutex_;
    std::condition_variable wake_;
    bool stop_ = false;
    std::thread worker_;
};

// A set of local decoders for one visit (see local_rx), with copies of its places and clock.
std::shared_ptr<LocalSet> local_set(const std::vector<double>& offsets, unsigned max_fec,
                                    const std::vector<gale::WordPlace>& places, const ClockFix& clk, uint64_t base,
                                    const Engine* eng, uint64_t acked, Engine* note) {
    auto set = std::make_shared<LocalSet>();
    set->decoded.store(base);
    set->places = places;
    set->clk = clk;
    set->base = base;
    set->rx = local_rx(offsets, max_fec, set->places, set->clk, base, eng, acked, note, &set->tell);
    return set;
}

// Decode here what the engine had not finished of a visit: every chunk held, from the
// first, on the decode thread. places and clk: the visit's own. Returns the decoders; the
// visit's decoding here goes on with them.
std::shared_ptr<LocalSet> take_over(Engine::Open& o, const std::vector<gale::WordPlace>& places, const ClockFix& clk,
                                    const std::vector<double>& offsets, unsigned max_fec, Engine* eng,
                                    LocalDecoder& dec) {
    const uint64_t base = o.chunks.empty() ? o.acked : o.chunks.front().start;
    auto set = local_set(offsets, max_fec, places, clk, base, eng, o.acked, eng);
    dec.post_chunks(set, std::make_shared<std::deque<Engine::Chunk>>(std::move(o.chunks)));
    std::fprintf(stderr, "ale-scan: visit %u: the engine had acknowledged %.1f s; decoding here from %.1f s%s\n", o.id,
                 o.acked / static_cast<double>(gale::AUDIO_RATE), base / static_cast<double>(gale::AUDIO_RATE),
                 o.ended ? " (visit ended: its last words)" : "");
    return set;
}

}  // namespace

int main(int argc, char** argv) {
    const char* plan_path = nullptr;
    const char* lag_path = nullptr;
    std::map<long long, std::string> replay;
    double t0 = 1700000000, hold_s = 1.0, max_hold_s = 120;
    bool replay_realtime = false, replay_live = false, no_wwv = false;
    double engine_lag_cap = 5.0;  // --engine-lag-cap: s past the dwell a radio visit waits for a lagging engine
    double stop_at = 0;  // --stop-at: exit cleanly after the visit that ends past this UTC
    double stream_now = 0;  // UTC of the latest samples read (wall clock for the radio, file time for replay)
    std::vector<double> offsets;
    bool offsets_given = false;
    unsigned max_fec = 3, threads = std::thread::hardware_concurrency();
    long cycles = 0;
    bool verbose = false;
    std::string engine_addr, overflow_addr, spool_dir, spool_fb, results_dir, results_fb, verdicts_fb, remote_results;
    gale::route::Params rp;
    std::string control_path, plan_dir, control_peer_unit;
    std::string wwv_live, wwv_args, wwv_dir = "local/wwv";
    double wwv_first_mins = 40, wwv_min_cn0 = 40, wwv_retry_mins = 15;
    double wwv_defer_mins = 0;  // --wwv-defer-mins: no WWV block in the first M minutes (src/wwv_defer.h)
    std::vector<double> wwv_bands = {2.5e6, 5e6, 10e6, 15e6, 20e6, 25e6};
    long wwv_blocks = 0;
    constexpr int WWV_RATE = 500000;  // 10 x 50 kHz, as wwv_live wants; covers the 100 kHz offset
#ifdef GALE_HAVE_SDRPLAY
    gale::Rsp2Options ro;
#endif
    // --source: the radio. A radio's own options are refused with the other one.
    std::string source = "rsp2";
    std::string rsp2_opt, rtl_opt, cat_opt;  // the first option given for each radio, for the refusal
    gale::rtl::RtlsdrOptions rto;
    gale::cat::Options cao;  // --source cat-audio (issue #172, route (b))
    for (int i = 1; i < argc; ++i) {
        auto need = [&](const char* o) -> const char* {
            if (i + 1 >= argc) { std::fprintf(stderr, "ale-scan: %s needs a value\n", o); std::exit(2); }
            return argv[++i];
        };
        const char* a = argv[i];
        if (!std::strcmp(a, "--plan")) plan_path = need(a);
        else if (!std::strcmp(a, "--lag-file")) lag_path = need(a);
        else if (!std::strcmp(a, "--replay")) {
            std::string v = need(a);
            auto eq = v.find('=');
            if (eq == std::string::npos) { std::fprintf(stderr, "ale-scan: --replay HZ=FILE\n"); return 2; }
            replay[std::atoll(v.substr(0, eq).c_str())] = v.substr(eq + 1);
        }
        else if (!std::strcmp(a, "--t0")) t0 = std::atof(need(a));
        else if (!std::strcmp(a, "--replay-realtime")) replay_realtime = true;
        else if (!std::strcmp(a, "--replay-live")) replay_live = true;
        else if (!std::strcmp(a, "--local-pace")) local_pace = std::atof(need(a));
        else if (!std::strcmp(a, "--engine-lag-cap")) engine_lag_cap = std::atof(need(a));
        else if (!std::strcmp(a, "--stop-at")) stop_at = std::atof(need(a));
        else if (!std::strcmp(a, "--no-wwv")) no_wwv = true;
        else if (!std::strcmp(a, "--engine")) engine_addr = need(a);
        else if (!std::strcmp(a, "--overflow-engine")) overflow_addr = need(a);
        else if (!std::strcmp(a, "--route-hand-off")) rp.hand_off_s = std::atof(need(a));
        else if (!std::strcmp(a, "--route-hand-off-sustain")) rp.hand_off_sustain_s = std::atof(need(a));
        else if (!std::strcmp(a, "--route-return")) rp.return_s = std::atof(need(a));
        else if (!std::strcmp(a, "--route-return-sustain")) rp.return_sustain_s = std::atof(need(a));
        else if (!std::strcmp(a, "--route-hard")) rp.hard_s = std::atof(need(a));
        else if (!std::strcmp(a, "--spool")) spool_dir = need(a);
        else if (!std::strcmp(a, "--spool-fallback")) spool_fb = need(a);
        else if (!std::strcmp(a, "--results")) results_dir = need(a);
        else if (!std::strcmp(a, "--results-fallback")) results_fb = need(a);
        else if (!std::strcmp(a, "--verdicts-fallback")) verdicts_fb = need(a);
        else if (!std::strcmp(a, "--remote-results")) remote_results = need(a);
        else if (!std::strcmp(a, "--control")) control_path = need(a);
        else if (!std::strcmp(a, "--control-peer-unit")) control_peer_unit = need(a);
        else if (!std::strcmp(a, "--default-service")) {
            default_service_arg = need(a);
            if (!valid_service(default_service_arg)) { std::fprintf(stderr, "ale-scan: --default-service: not a service name\n"); return 2; }
        }
        else if (!std::strcmp(a, "--services")) {
            std::string list = need(a), sv;
            std::istringstream ls(list);
            while (std::getline(ls, sv, ',')) {
                if (!valid_service(sv)) { std::fprintf(stderr, "ale-scan: --services: not a service name\n"); return 2; }
                launch_services.insert(sv);
            }
        }
        else if (!std::strcmp(a, "--plan-dir")) plan_dir = need(a);
        else if (!std::strcmp(a, "--own")) identity.path = need(a);
        else if (!std::strcmp(a, "--trim-file")) trim_path = need(a);
        else if (!std::strcmp(a, "--hold-secs")) hold_s = std::atof(need(a));
        else if (!std::strcmp(a, "--max-hold-secs")) max_hold_s = std::atof(need(a));
        else if (!std::strcmp(a, "--threads")) threads = static_cast<unsigned>(std::atoi(need(a)));
        else if (!std::strcmp(a, "--cycles")) cycles = std::atol(need(a));
        else if (!std::strcmp(a, "--wwv-live")) wwv_live = need(a);
        else if (!std::strcmp(a, "--wwv-args")) wwv_args = need(a);
        else if (!std::strcmp(a, "--wwv-dir")) wwv_dir = need(a);
        else if (!std::strcmp(a, "--wwv-first-mins")) wwv_first_mins = std::atof(need(a));
        else if (!std::strcmp(a, "--wwv-defer-mins")) wwv_defer_mins = std::atof(need(a));
        else if (!std::strcmp(a, "--wwv-min-cn0")) wwv_min_cn0 = std::atof(need(a));
        else if (!std::strcmp(a, "--wwv-retry-mins")) wwv_retry_mins = std::atof(need(a));
        else if (!std::strcmp(a, "--wwv-bands")) {
            std::vector<double> mhz;
            if (!gale::parse_offsets(need(a), mhz)) { std::fprintf(stderr, "ale-scan: bad --wwv-bands\n"); return 2; }
            wwv_bands.clear();
            for (double m : mhz) wwv_bands.push_back(m * 1e6);
        }
        else if (!std::strcmp(a, "-v") || !std::strcmp(a, "--verbose")) verbose = true;
        else if (!std::strcmp(a, "--max-fec")) {
            char* end = nullptr;
            long v = std::strtol(need(a), &end, 10);
            if (*end || v < 0 || v > 24) { std::fprintf(stderr, "ale-scan: --max-fec takes 0..24\n"); return 2; }
            max_fec = static_cast<unsigned>(v);
        }
        else if (!std::strcmp(a, "--soft")) ale::ALEDecoder::set_soft_combining(true);
        else if (!std::strcmp(a, "--offsets")) {
            if (!gale::parse_offsets(need(a), offsets)) { std::fprintf(stderr, "ale-scan: bad --offsets\n"); return 2; }
            offsets_given = true;
        }
        else if (!std::strcmp(a, "--source")) {
            source = need(a);
            if (source != "rsp2" && source != "rtlsdr" && source != "cat-audio") {
                std::fprintf(stderr, "ale-scan: --source is rsp2, rtlsdr or cat-audio\n");
                return 2;
            }
        }
        else if (!std::strcmp(a, "--scan-squelch")) {
            const std::string v = need(a);
            if (cat_opt.empty()) cat_opt = a;
            if (v == "off") g_scan_squelch_db = -1;
            else {
                char* end = nullptr;
                const double db = std::strtod(v.c_str(), &end);
                if (v.empty() || *end || !(db >= 0) || db > 30) {
                    std::fprintf(stderr, "ale-scan: --scan-squelch takes 0..30 dB, or off\n");
                    return 2;
                }
                g_scan_squelch_db = db;
            }
        }
        else if (!std::strcmp(a, "--audio-device") || !std::strcmp(a, "--cat-port") || !std::strcmp(a, "--data-file")
                 || !std::strcmp(a, "--cat-helper") || !std::strcmp(a, "--audio-file")
                 || !std::strcmp(a, "--cat-p95-ms") || !std::strcmp(a, "--settle-ms")) {
            const std::string v = need(a);
            if (cat_opt.empty()) cat_opt = a;
            if (!std::strcmp(a, "--audio-device")) cao.device = v;
            else if (!std::strcmp(a, "--cat-port")) cao.cat_port = v;
            else if (!std::strcmp(a, "--data-file")) cao.data_file = v;
            else if (!std::strcmp(a, "--cat-helper")) cao.helper = v;
            else if (!std::strcmp(a, "--cat-p95-ms") || !std::strcmp(a, "--settle-ms")) {
                char* end = nullptr;
                const long ms = std::strtol(v.c_str(), &end, 10);
                if (v.empty() || *end || ms < 0 || ms > 5000) {
                    std::fprintf(stderr, "ale-scan: %s takes 0..5000 ms\n", a);
                    return 2;
                }
                (!std::strcmp(a, "--cat-p95-ms") ? cao.cat_p95_ms : cao.settle_ms) = ms;
            }
            else {
                auto eq = v.find('=');
                if (eq == std::string::npos) { std::fprintf(stderr, "ale-scan: --audio-file HZ=FILE\n"); return 2; }
                cao.files[std::atoll(v.substr(0, eq).c_str())] = v.substr(eq + 1);
            }
        }
        else if (!std::strcmp(a, "--rtl-index") || !std::strcmp(a, "--rtl-gain") || !std::strcmp(a, "--rtl-direct")
                 || !std::strcmp(a, "--rtl-ppm")) {
            const char* v = need(a);
            char* end = nullptr;
            if (rtl_opt.empty()) rtl_opt = a;
            if (!std::strcmp(a, "--rtl-direct") && !std::strcmp(v, "auto")) {
                rto.direct = -1;
                continue;
            }
            const double x = std::strtod(v, &end);
            const bool whole = x == std::floor(x);
            bool ok = *v && !*end;
            if (!std::strcmp(a, "--rtl-index")) { ok = ok && whole && x >= 0 && x < 256; rto.index = static_cast<uint32_t>(x); }
            else if (!std::strcmp(a, "--rtl-gain")) { ok = ok && x >= 0 && x <= 60; rto.gain_db = x; }
            else if (!std::strcmp(a, "--rtl-direct")) { ok = ok && whole && x >= 0 && x <= 2; rto.direct = static_cast<int>(x); }
            else { ok = ok && whole && std::fabs(x) <= 1000; rto.ppm = static_cast<int>(x); }
            if (!ok) {
                std::fprintf(stderr, "ale-scan: bad %s %s (see --help)\n", a, v);
                return 2;
            }
        }
#ifdef GALE_HAVE_SDRPLAY
        else if (!std::strcmp(a, "--serial")) ro.serial = need(a);
        else if (!std::strcmp(a, "--lna")) ro.lna_state = std::atoi(need(a));
        else if (!std::strcmp(a, "--lna-high")) ro.lna_high = std::atoi(need(a));
        else if (!std::strcmp(a, "--lna-low")) ro.lna_low = std::atoi(need(a));
        else if (!std::strcmp(a, "--ifgr")) ro.if_gr_db = std::atoi(need(a));
        else if (!std::strcmp(a, "--antenna")) ro.antenna = need(a)[0];
#endif
        else if (!std::strcmp(a, "-h") || !std::strcmp(a, "--help")) { usage(); return 0; }
        else { std::fprintf(stderr, "ale-scan: unknown option %s\n", a); usage(); return 2; }
    }
    if (!plan_path) { usage(); return 2; }
#ifdef GALE_HAVE_SDRPLAY
    for (int i = 1; i < argc && rsp2_opt.empty(); ++i)
        for (const char* o : {"--serial", "--lna", "--lna-high", "--lna-low", "--ifgr", "--antenna"})
            if (!std::strcmp(argv[i], o)) rsp2_opt = o;
#endif
    if (source == "rtlsdr" && !rsp2_opt.empty()) {
        std::fprintf(stderr, "ale-scan: %s is an RSP2 option; this run's source is rtlsdr\n", rsp2_opt.c_str());
        return 2;
    }
    if (source == "rsp2" && !rtl_opt.empty()) {
        std::fprintf(stderr, "ale-scan: %s is an RTL-SDR option: give --source rtlsdr\n", rtl_opt.c_str());
        return 2;
    }
    if (source != "cat-audio" && !cat_opt.empty()) {
        std::fprintf(stderr, "ale-scan: %s is a cat-audio option: give --source cat-audio\n", cat_opt.c_str());
        return 2;
    }
    if (source == "cat-audio") {
        const std::string other = !rsp2_opt.empty() ? rsp2_opt : !rtl_opt.empty() ? rtl_opt : !replay.empty() ? "--replay" : "";
        if (!other.empty()) {
            std::fprintf(stderr, "ale-scan: %s is not a cat-audio option\n", other.c_str());
            return 2;
        }
        if (cao.data_file.empty() || cao.cat_port.empty() || (cao.device.empty() && cao.files.empty())) {
            std::fprintf(stderr, "ale-scan: --source cat-audio needs --data-file, --cat-port and --audio-device\n");
            return 2;
        }
        if (cao.helper.empty()) {
            char self[4096];
            const ssize_t k = ::readlink("/proc/self/exe", self, sizeof self - 1);
            std::string dir = k > 0 ? std::string(self, static_cast<size_t>(k)) : std::string(argv[0]);
            dir = dir.find('/') == std::string::npos ? "." : dir.substr(0, dir.find_last_of('/'));
            cao.helper = dir + "/radio_cat.py";
        }
    }
    if (engine_addr.empty() && (!overflow_addr.empty() || !spool_dir.empty())) {
        std::fprintf(stderr, "ale-scan: --overflow-engine and --spool need --engine (the station's own)\n");
        return 2;
    }
    if (!(rp.return_s < rp.hand_off_s && rp.hand_off_s <= rp.hard_s)) {
        std::fprintf(stderr, "ale-scan: routing thresholds must be --route-return < --route-hand-off <= --route-hard\n");
        return 2;
    }
    if (threads == 0) threads = 1;
    // Local decoding is CPU-bound on a small radio host: search only the exact
    // frequency. An engine has CPU to spare: full search.
    const std::vector<double> local_offsets = offsets_given ? offsets : std::vector<double>{0};
    const std::vector<double> engine_offsets = offsets_given ? offsets : gale::default_offsets();

    Plan plan;
    std::string err;
    if (!load_plan(plan_path, plan, err)) { std::fprintf(stderr, "ale-scan: %s\n", err.c_str()); return 2; }
    // A WWV block decimates the stream to WWV_RATE: a rate it does not divide is refused here
    // when the plan's WWV blocks would run, and otherwise no block runs (a plan switched in
    // keeps the rate). WwvDecimator throws on such a rate; it is caught here, not mid-scan.
    std::string wwv_rate_err;
    bool wwv_rate_fits = true;
    try {
        gale::WwvDecimator probe(plan.rate, WWV_RATE);
    } catch (const std::exception& e) {
        wwv_rate_fits = false;
        char b[320];
        std::snprintf(b, sizeof b, "plan rate %.0f S/s: its WWV blocks decimate to %d S/s (%s); give a rate that "
                      "is a whole multiple of it (2000000 for an RTL-SDR), drop the wwv line, or --no-wwv",
                      plan.rate, WWV_RATE, e.what());
        wwv_rate_err = b;
    }
    if (!wwv_rate_fits && plan.wwv_hz != 0 && !wwv_live.empty() && !no_wwv) {
        std::fprintf(stderr, "ale-scan: %s\n", wwv_rate_err.c_str());
        return 2;
    }
    // An audio receiver's plan (one channel a window, centre = dial, 48 kHz) and cat-audio go together.
    if ((source == "cat-audio") != plan.audio_receiver) {
        std::fprintf(stderr, "ale-scan: %s\n", plan.audio_receiver
                     ? "the plan says \"receiver audio\": it is for --source cat-audio"
                     : "--source cat-audio needs an audio receiver's plan (tools/qrg_plan.py --audio-receiver)");
        return 2;
    }
    if (plan.audio_receiver) {
        for (auto& w : plan.windows)
            if (w.dials_hz.size() != 1 || std::llround(w.dials_hz[0]) != std::llround(w.center_hz)) {
                std::fprintf(stderr, "ale-scan: an audio receiver's plan has one channel a window, centred on its dial\n");
                return 2;
            }
        if (plan.rate != gale::cat::RATE) {
            std::fprintf(stderr, "ale-scan: an audio receiver's plan is at rate 48000\n");
            return 2;
        }
    }
    if (source == "rtlsdr") {  // with --replay too: the files stand in for the RTL-SDR
        std::vector<gale::rtl::PlanWindow> pw;
        for (auto& w : plan.windows) pw.push_back({w.center_hz, w.dials_hz});
        std::vector<std::string> warn;
        if (!gale::rtl::plan_check(plan.rate, plan.bw_khz, pw, rto.direct, err, warn)) {
            std::fprintf(stderr, "ale-scan: rtlsdr: %s\n", err.c_str());
            return 2;
        }
        for (auto& w : warn) std::fprintf(stderr, "ale-scan: rtlsdr: %s\n", w.c_str());
    }
    set_word_services(plan);
    {
        const std::string pp = plan_path;
        std::lock_guard<std::mutex> lk(full_m);
        full_plan = std::make_shared<const Plan>(plan);
        full_name = pp.substr(pp.find_last_of('/') == std::string::npos ? 0 : pp.find_last_of('/') + 1);
    }
    if (!trim_path.empty() && read_trim_file()) {
        trim_active = true;
        Plan t = trimmed(plan);
        if (t.windows.empty()) {
            std::fprintf(stderr, "ale-scan: trim on (%s) would leave no channel: scanning the whole plan\n", trim_path.c_str());
        } else {
            std::fprintf(stderr, "ale-scan: trim on (%s): only the auto channels of the trimmable services\n", trim_path.c_str());
            plan = std::move(t);
        }
    }
    // The identity: read now (a missing or empty file is said, and the scan goes on: it
    // receives only), then again on SIGHUP, by a thread that waits for it.
    if (!identity.path.empty()) {
        reload_identity();
        struct sigaction sa {};
        sa.sa_handler = on_identity_hup;
        sigemptyset(&sa.sa_mask);
        sa.sa_flags = SA_RESTART;
        sigaction(SIGHUP, &sa, nullptr);
        std::thread([] {
            for (;;) {
                std::this_thread::sleep_for(std::chrono::milliseconds(200));
                if (identity_hup.exchange(false)) reload_identity();
            }
        }).detach();
    }

    std::unique_ptr<gale::IqSource> src;
    if (source == "cat-audio") src = std::make_unique<gale::cat::CatAudioSource>(cao);
    else if (!replay.empty() && replay_live) src = std::make_unique<gale::LiveReplaySource>(replay, t0);
    else if (!replay.empty()) src = std::make_unique<gale::ReplaySource>(replay, t0, replay_realtime);
    else if (source == "rtlsdr") {
#ifdef GALE_HAVE_RTLSDR
        src = gale::make_rtlsdr_source(rto);
#else
        std::fprintf(stderr, "ale-scan: built without librtlsdr; --source rtlsdr needs it\n");
        return 2;
#endif
    }
#ifdef GALE_HAVE_SDRPLAY
    else src = gale::make_rsp2_source(ro);
#else
    else { std::fprintf(stderr, "ale-scan: built without the SDRplay API; only --replay works\n"); return 2; }
#endif

    // Channelizers per window, built once (filters and AGC level carry over between visits).
    Chans chans;
    size_t total = 0;
    if (!build_channels(plan, chans, total, err)) { std::fprintf(stderr, "ale-scan: %s\n", err.c_str()); return 2; }
    std::fprintf(stderr, "ale-scan: %zu channels in %zu windows, %.0f S/s, bw %.0f kHz, dwell %.1f s, %u threads, %s\n",
                 total, plan.windows.size(), plan.rate, plan.bw_khz, plan.dwell, threads,
                 chans[0][0]->describe().c_str());
    std::fprintf(stderr, "ale-scan: local decoding: max-fec %u, %s decisions\n", max_fec,
                 ale::ALEDecoder::soft_combining() ? "soft" : "hard");
    if (plan.wwv_hz != 0 && wwv_live.empty())
        std::fprintf(stderr, "ale-scan: plan has a wwv block but no --wwv-live: skipping clock sync\n");
    std::system(("mkdir -p '" + wwv_dir + "'").c_str());

    // The control socket, when asked for. Opened before the radio and the engine link
    // start their threads, so its umask change touches nothing else.
    std::unique_ptr<Control> ctl;
    gale::ctl::Server ctl_server;
    if (!control_path.empty()) {
        ctl = std::make_unique<Control>();
        std::string pp = plan_path, base = pp.substr(pp.find_last_of('/') == std::string::npos ? 0 : pp.find_last_of('/') + 1);
        if (plan_dir.empty()) plan_dir = pp.find('/') == std::string::npos ? "." : pp.substr(0, pp.find_last_of('/'));
        if (plan_dir.empty()) plan_dir = "/";
        ctl->plan_dir = plan_dir;
        ctl->pub.view = make_view(plan, base);
        Control* cp = ctl.get();
        if (!control_peer_unit.empty() && !ctl_server.set_peer_unit(control_peer_unit)) {
            std::fprintf(stderr, "ale-scan: --control-peer-unit: not a NAME.service unit name\n");
            return 2;
        }
        if (!ctl_server.start(control_path, [cp](const std::string& l) { return handle_command(*cp, l); }, err)) {
            std::fprintf(stderr, "ale-scan: %s\n", err.c_str());
            return 2;
        }
        std::fprintf(stderr, "ale-scan: control socket %s (plans from %s)%s%s\n", control_path.c_str(), plan_dir.c_str(),
                     control_peer_unit.empty() ? "" : "; served only to ", control_peer_unit.c_str());
    }

    auto* cat_src = dynamic_cast<gale::cat::CatAudioSource*>(src.get());
    if (!src->open(plan.rate, plan.bw_khz, err)) {
        std::fprintf(stderr, "ale-scan: %s\n", err.c_str());
        return cat_src ? 2 : 1;  // cat-audio: the helper refused, before any audio
    }
    std::fprintf(stderr, "ale-scan: source %s\n", src->name().c_str());
    // 141B at start (Td = 1 / scan_rate, else the dwell): the data file's CAT p95 and settle must leave one word.
    const double cat_td = plan.scan_rate > 0 ? 1.0 / plan.scan_rate : plan.dwell;
    if (cat_src) {
        const std::string why = gale::cat::dwell_refusal(cat_src->ready(), cat_td);
        if (!why.empty()) {
            std::fprintf(stderr, "ale-scan: cat-audio: refused: %s\n", why.c_str());
            src->close();
            return 2;
        }
        std::fprintf(stderr, "ale-scan: cat-audio: Td %.0f ms, CAT p95 %.0f ms, settle %.0f ms: %.0f ms of audio a visit "
                     "(ROUTE (b) TEST PATH: ale-scan is a second CAT writer, docs/cat-hamlib.md)\n", cat_td * 1e3,
                     cat_src->ready().cat_p95_s * 1e3, cat_src->ready().after_set_s * 1e3,
                     (cat_td - cat_src->ready().cat_p95_s - cat_src->ready().after_set_s) * 1e3);
    }
    unsigned long long cat_visits = 0, cat_short = 0;
    // cat-audio (issue #177): why the audio ended, when it did ("" while it runs). The scan stops on it and ale-scan
    // exits 1, so tester-scan's run.sh starts it again; a tune without audio is never counted as a visit. Alex,
    // 2026-12-08: "it should have failed loudly": a scanner that cannot hear says so in one line that starts with
    // ERROR, its UTC time and the cause, every time (deploy/tester-scan/view.py puts it in a banner).
    std::string cat_audio_lost;
    auto cat_error = [](const std::string& why) {
        std::fprintf(stderr, "ERROR %s ale-scan: cat-audio: %s; exiting 1 to be started again\n",
                     gale::utc_string(gale::now_unix()).c_str(), why.c_str());
    };
    auto cat_lost = [&] {
        if (!cat_src || stop_signal.load()) return;
        cat_audio_lost = cat_src->failure();
        if (cat_audio_lost.empty()) cat_audio_lost = "the audio ended";
        cat_error("the audio stopped: " + cat_audio_lost);
    };
    // cat-audio, rule A (issue #176): MIL-STD-188-141B A.5.5.3.2 has a scanning station that detects ALE
    // signaling within its dwell attempt to achieve word sync. A detection without word sync (the stage-1 tone
    // detector, or a candidate that failed FEC) holds the visit at most 2 Trw past it: our own reading of what
    // that attempt needs, the most time a whole word takes to arrive from any phase. Word sync or a decoded word
    // holds it by --hold-secs, as on every source. The SDR sources keep --hold-secs for any activity.
    const double cat_detect_hold = std::min(hold_s, 2 * gale::cat::TRW_S);
    // cat-audio's line a minute (issue #176): visits, the visit interval (tune to tune) p50 and max, the visits
    // held past their listen by ALE activity, and the words printed. The log shows the scan moving.
    using SteadyClock = std::chrono::steady_clock;
    SteadyClock::time_point cat_last_tune{}, cat_minute_from = SteadyClock::now();
    bool cat_tuned = false;
    std::vector<double> cat_iv;
    // cat-audio's visit clock (issue #180): visits on a fixed Td cadence, the tune and setup inside the slot.
    gale::cat::VisitClock cat_clock(cat_td, cat_src ? std::max(cat_src->ready().cat_p95_s, 0.0) + cat_src->ready().after_set_s : 0);
    double cat_slot_end = 0;
    bool cat_prev_held = false;  // the visit before was held past its listen: the clock starts again
    unsigned long long cat_min_visits = 0, cat_min_held = 0, cat_words_from = words_printed.load();
    auto* rtl_src = dynamic_cast<gale::rtl::RtlsdrSource*>(src.get());
    if (rtl_src) {
        std::vector<gale::rtl::PlanWindow> pw;
        for (auto& w : plan.windows) pw.push_back({w.center_hz, w.dials_hz});
        std::vector<std::string> warn;
        std::string e2;
        gale::rtl::plan_check(plan.rate, plan.bw_khz, pw, rtl_src->direct_mode(), e2, warn);
        std::fprintf(stderr, "ale-scan: rtlsdr: direct sampling %d, %s\n", rtl_src->direct_mode(),
                     rtl_src->gain_status().c_str());
        for (auto& w : warn) std::fprintf(stderr, "ale-scan: rtlsdr: %s\n", w.c_str());
    }

    // A stop signal ends the scan at the next block, not the process: the engine is let
    // finish what it was sent. One signal only: a second ends the process at once.
    {
        struct sigaction sa {};
        sa.sa_handler = on_stop_signal;
        sigemptyset(&sa.sa_mask);
        sa.sa_flags = SA_RESTART | SA_RESETHAND;
        for (int sg : {SIGTERM, SIGINT, SIGHUP})
            if (sg != SIGHUP || identity.path.empty()) sigaction(sg, &sa, nullptr);  // --own: HUP reloads it
    }

    // Results the overflow engine sends back (FILE frames), into the store.
    std::unique_ptr<gale::route::VerdictShipper> shipper;
    std::unique_ptr<gale::route::FileSink> results;
    if (!results_dir.empty())
        results = std::make_unique<gale::route::FileSink>(
            results_dir, results_fb, [&shipper](const std::string& name, const std::string& path) {
                if (!gale::route::ends_with(name, ".done")) return;
                if (shipper) shipper->done(name);
                ::unlink(path.c_str());
            }, verdicts_fb, remote_results);
    auto sink = [&results](const std::vector<uint8_t>& payload, std::vector<uint8_t>& ack) {
        if (results) results->frame(payload, ack);
    };
    auto link_sink = [&results](const std::vector<uint8_t>& payload, gale::route::Link& l) {
        std::vector<uint8_t> ack;
        if (results) results->frame(payload, ack);
        if (!ack.empty()) l.send(gale::proto::FILE_ACK, ack);
    };

    std::unique_ptr<Engine> engine, overflow;
    if (!engine_addr.empty()) {
        engine = std::make_unique<Engine>(engine_addr, engine_offsets, max_fec);
        if (results) engine->file_sink(sink);
        engine->start();
    }
    if (!overflow_addr.empty()) {
        overflow = std::make_unique<Engine>(overflow_addr, engine_offsets, max_fec, true);
        if (results) overflow->file_sink(sink);
        overflow->start();
    }

    // Routing (docs/decode-routing.md): new visits go to the station's engine, and to the
    // overflow engine while the station's backlog says it cannot keep up (rp, with
    // hysteresis); with no engine able to take a visit now, it is spooled and drained later.
    gale::route::Hysteresis route(rp);
    std::atomic<int> drain_to{0};  // where the drainer may send: 0 nowhere, 1 the station's engine, 2 overflow
    std::atomic<bool> overflow_ok{false};
    std::atomic<uint64_t> spooled_visits{0};
    std::unique_ptr<gale::route::SpoolWriter> spool;
    std::unique_ptr<gale::route::Drainer> drainer;
    if (!spool_dir.empty()) {
        std::vector<std::string> sdirs{spool_dir};
        if (!spool_fb.empty()) sdirs.push_back(spool_fb);
        for (auto& d : sdirs) gale::route::mkdirs(d);
        if (int n = gale::route::adopt_orphans(sdirs))
            std::fprintf(stderr, "ale-scan: spool: %d job(s) left open by an earlier run closed as they are, to drain\n", n);
        if (int n = gale::route::requeue_bad(sdirs))
            std::fprintf(stderr, "ale-scan: spool: %d file(s) set aside in bad/ by an earlier run back in the drain, once more\n", n);
        if (int n = gale::route::drop_empty_jobs(sdirs))
            std::fprintf(stderr, "ale-scan: spool: %d job(s) with no visit in them removed\n", n);
        spool = std::make_unique<gale::route::SpoolWriter>(spool_dir, spool_fb.empty() ? spool_dir : spool_fb);
        gale::route::Drainer::Config dc;
        dc.dirs = sdirs;
        dc.offsets = engine_offsets;
        dc.max_fec = max_fec;
        dc.target = [&]() -> std::string {
            const int t = drain_to.load();
            return t == 1 ? engine_addr : t == 2 ? overflow_addr : std::string();
        };
        dc.print = [](const std::string& js) {
            double khz, u;
            if (gale::route::WordLedger::fields(js, khz, u) && !ledger.claim(khz, u)) return false;
            const std::string line = with_service(js);
            note_cue(line);
            std::lock_guard<std::mutex> lk(out_mtx);
            std::fwrite(line.data(), 1, line.size(), stdout);
            std::fputc('\n', stdout);
            std::fflush(stdout);
            ++words_printed;
            return true;
        };
        dc.file = link_sink;
        drainer = std::make_unique<gale::route::Drainer>(dc);
    }
    if (overflow && results) {
        gale::route::VerdictShipper::Config vc;
        vc.dir = results_dir;
        vc.offsets = engine_offsets;
        vc.max_fec = max_fec;
        vc.target = [&]() -> std::string { return overflow_ok.load() ? overflow_addr : std::string(); };
        vc.file = link_sink;
        shipper = std::make_unique<gale::route::VerdictShipper>(vc);
    }
    if (engine)
        std::fprintf(stderr, "ale-scan: route: %s%s%s; a backlog over %.0f s %s\n",
                     overflow ? "overflow engine " : "no overflow engine: the station decodes everything",
                     overflow ? overflow_addr.c_str() : "",
                     overflow ? (" takes new visits past " + fmt_num(rp.hand_off_s, "%.0f") + " s of station backlog for "
                                 + fmt_num(rp.hand_off_sustain_s, "%.0f") + " s, back under " + fmt_num(rp.return_s, "%.0f")
                                 + " s for " + fmt_num(rp.return_sustain_s, "%.0f") + " s").c_str() : "",
                     rp.hard_s, spool ? ("spools to " + spool_dir).c_str() : "stays on its engine (no --spool)");
    // The live target for a new visit.
    auto choose = [&](bool local_only) -> Engine* {
        const bool p_up = engine && engine->up();
        if (local_only) return p_up ? engine.get() : nullptr;  // never the overflow engine
        const bool o_ok = overflow && overflow->up() && overflow->lag_s() < rp.hard_s;
        if (route.on() && o_ok) return overflow.get();
        if (p_up) return engine.get();
        if (o_ok) return overflow.get();
        return nullptr;
    };
    // Each block and each visit: the station's backlog into the hysteresis (one line per
    // hand-off and per return), and where the drainer may send.
    auto route_tick = [&] {
        if (!engine) return;
        const bool p_up = engine->up();
        const double lag = p_up ? engine->lag_s() : 0;
        overflow_ok = overflow && overflow->up() && overflow->lag_s() < rp.hand_off_s;
        if (overflow) {
            const int ev = route.update(gale::route::mono_s(), lag);
            if (ev > 0)
                std::fprintf(stderr, "ale-scan: route: OVERFLOW to %s: %s%s\n", overflow_addr.c_str(), route.why().c_str(),
                             overflow_ok ? "" : " (it is not there now: the station keeps everything)");
            else if (ev < 0)
                std::fprintf(stderr, "ale-scan: route: RETURN to the station: %s\n", route.why().c_str());
        }
        int t = 0;
        if (overflow_ok && route.on()) t = 2;
        else if (p_up && lag < rp.return_s) t = 1;
        else if (!p_up && overflow_ok) t = 2;
        drain_to = t;
        if (drainer && t) drainer->wake();
    };
    Engine* visit_eng = nullptr;  // the engine of the visit in hand (operator records go to it)

    gale::Pool pool(threads);
    // Local decoding: its own thread and pool (see LocalDecoder).
    auto local_dec = std::make_unique<LocalDecoder>(threads);
    LagPublisher lag_publisher(lag_path, [&] {
        return local_dec->behind_s() + (engine ? engine->lag_s() : 0.0);
    });
    // The engine link broke: decode here what it had not finished. Visit cur, still in
    // progress, is taken over into *rx (starting at audio sample *base) when rx is given;
    // every other visit is decoded to its end.
    // The engine link broke: decode here (on the decode thread) what it had not finished.
    // Visit cur, still in progress, is taken over into *set when set is given, and the
    // audio held for it is copied to *recent (for its return to the engine): true when it
    // was. Every other visit is decoded to its end.
    LocalDecoder* local_dec_p = local_dec.get();
    // An unfinished visit of a lost engine goes to the spool, from the audio held for it
    // (a few seconds before its last ACK, as a lead-in): an engine decodes it later.
    auto spool_open = [&](Engine::Open& o) {
        if (o.chunks.empty() || o.places.empty()) return;
        const uint64_t start = o.chunks.front().start;
        const auto& p0 = o.places[0];
        std::vector<ChanPlace> ch;
        for (auto& p : o.places) ch.push_back({p.dial_hz, p.decim, p.delay_in});
        const double t0 = p0.visit_t0 + static_cast<double>(start) * p0.decim / p0.rate;
        const std::string job = gale::route::SpoolWriter::job_name("v" + std::to_string(o.id));
        spool->begin(job);
        spool->frame(job, gale::proto::VISIT, visit_payload(o.id, p0.window, p0.rate, t0, p0.gap, o.clk, ch, true, true, start));
        {
            // The lost engine printed the words that ended a word's length before its last ACK.
            const double lw = gale::FreqShift::DELAY + gale::WORD_SAMPLES + gale::WORD_SAMPLES / 2;
            const double s8 = std::max(0.0, static_cast<double>(o.acked) - lw);
            const double cut = p0.visit_t0 + (s8 * p0.decim - p0.delay_in) / p0.rate + (o.clk.valid ? o.clk.offset_s : 0);
            gale::proto::Out c;
            c.put<double>(cut);
            spool->frame(job, gale::route::SPOOL_CUT, c.b);
        }
        uint64_t n = 0;
        for (auto& c : o.chunks) {
            const size_t k = c.per_ch.empty() ? 0 : c.per_ch[0].size();
            spool->frame(job, gale::proto::AUDIO, audio_payload(o.id, c.per_ch, 0, k, false, false));
            n += k;
        }
        gale::proto::Out e;
        e.put<uint32_t>(o.id);
        spool->frame(job, gale::proto::END, e.b);
        spool->end(job);
        ++spooled_visits;
        std::fprintf(stderr, "ale-scan: visit %u: %.1f s the lost engine had not finished spooled (job %s)\n", o.id,
                     n / static_cast<double>(gale::AUDIO_RATE), job.c_str());
    };
    // An engine link broke: what it had not finished is decoded elsewhere. Visit cur, still
    // in progress, is taken over here (on the decode thread) into *set when set is given,
    // and the audio held for it is copied to *recent (for its return to an engine): true
    // when it was. Every other visit goes to the spool (with --spool) or is decoded here.
    auto engine_lost = [&](Engine* e, uint32_t cur, std::vector<gale::WordPlace>* places, const ClockFix* clk,
                           std::shared_ptr<LocalSet>* set, std::vector<std::deque<int16_t>>* recent) -> bool {
        bool filled = false;
        for (auto& o : e->lose()) {
            if (o.chunks.empty()) continue;
            if (o.id == cur) {
                if (!set) continue;
                if (recent) {
                    for (size_t c = 0; c < recent->size(); ++c) {
                        (*recent)[c].clear();
                        for (auto& ch : o.chunks)
                            if (c < ch.per_ch.size()) (*recent)[c].insert((*recent)[c].end(), ch.per_ch[c].begin(), ch.per_ch[c].end());
                    }
                    filled = true;
                }
                *set = take_over(o, *places, *clk, local_offsets, max_fec, e, *local_dec_p);
                continue;
            }
            if (spool) {
                spool_open(o);
                continue;
            }
            auto r = take_over(o, o.places, o.clk, local_offsets, max_fec, e, *local_dec_p);
            local_dec_p->post_finish(r);
        }
        return filled;
    };
    auto check_lost = [&](uint32_t cur) {
        if (engine && engine->lost()) engine_lost(engine.get(), cur, nullptr, nullptr, nullptr, nullptr);
        if (overflow && overflow->lost()) engine_lost(overflow.get(), cur, nullptr, nullptr, nullptr, nullptr);
    };
    const size_t BLOCK = static_cast<size_t>(plan.rate / 50);  // 20 ms
    gale::IqBlock blk;
    std::vector<gale::cf> iq;
    double last_wwv = -1e18;
    // Last WWV clock fix, kept across restarts in <wwv-dir>/clock.json.
    ClockFix clock_fix;
    const std::string clock_path = wwv_dir + "/clock.json";
    if (load_clock(clock_path, clock_fix)) {
        std::fprintf(stderr, "ale-scan: clock fix from %s: offset %+.3f ms (age %.0f s)\n", clock_path.c_str(),
                     clock_fix.offset_s * 1e3, now_unix() - clock_fix.t_unix);
        // A fix younger than the sync interval counts: a restart goes straight to ALE.
        last_wwv = clock_fix.t_unix;
        wwv_blocks = 1;
    }
    bool running = true;
    double count_retry_at = 0;
    // A block that did not confirm is tried again soon, not a plan interval later:
    // after wwv_retry_mins, doubling up to the plan's interval. A confirmed block resets it.
    double wwv_retry_at = 0, wwv_retry_s = wwv_retry_mins * 60;
    uint32_t visit_id = 0;
    uint64_t visits_done = 0, local_visits = 0, gap_visits = 0;
    // Automatic gain per window: extra LNA attenuation steps, raised on ADC overload or
    // a peak above -6 dBFS, lowered again after a run of quiet visits.
    std::vector<int> lna_extra(plan.windows.size(), 0), quiet_visits(plan.windows.size(), 0);

    // Operator orders from the control socket, as the loop applies them. Orders are taken
    // only here, on the loop's own thread: at a visit's start, or at a block boundary
    // when `pending` is seen. A WWV block never takes them, so a hold that arrives during
    // one waits for its end rather than cutting the clock sync short. A hold never stops
    // what runs at a cycle's start: each held visit is a cycle of its own, so a WWV block
    // that falls due, the engine reconnect, --stop-at and --cycles all go on as they would.
    // The loop never waits for ctl->m: it only try_locks it, and what it cannot do now it
    // does at the next block.
    HoldState op;
    std::unique_ptr<Prepared> switch_to;  // a plan the control thread built, waiting for a visit boundary
    std::string op_note;
    const char* pub_state = "starting";
    bool pub_remote = false, pub_dirty = false;
    auto try_publish = [&] {
        if (!ctl) return;
        std::unique_lock<std::mutex> lk(ctl->m, std::try_to_lock);
        if (!lk.owns_lock()) { pub_dirty = true; return; }
        Pub& p = ctl->pub;
        p.state = pub_state;
        p.held = op;
        p.visit = visit_id;
        p.visits = visits_done;
        p.wwv_blocks = wwv_blocks;
        p.clock_valid = clock_fix.valid;
        p.count_valid = clock_fix.count_valid;
        p.engine_up = engine && engine->up();
        p.remote = pub_remote;
        p.last_wwv = last_wwv > 0 ? last_wwv : 0;
        p.note = op_note;
        pub_dirty = false;
    };
    auto publish = [&](const char* state, bool remote_now) {
        pub_state = state;
        pub_remote = remote_now;
        try_publish();
    };
    auto op_state = [&] { return !op.on ? "scan" : op.rec_c >= 0 ? "recording" : "held"; };
    // Take waiting orders. in_visit: a visit of window cur_w is in hand (vid, remote).
    // Returns true when the visit must end for the order to apply (another window, a
    // recording that stops, a plan switch).
    auto take_orders = [&](bool in_visit, size_t cur_w, uint32_t vid, bool remote_now) -> bool {
        bool have = false;
        HoldState want;
        {
            std::unique_lock<std::mutex> lk(ctl->m, std::try_to_lock);
            if (!lk.owns_lock()) return false;  // `pending` stays set: taken at the next block
            ctl->pending.store(false, std::memory_order_relaxed);
            if (ctl->next) switch_to = std::move(ctl->next);
            have = ctl->hold_order;
            ctl->hold_order = false;
            want = ctl->want;
        }
        if (have && want.on && (want.w >= plan.windows.size()
                                || (want.rec_c >= 0 && static_cast<size_t>(want.rec_c) >= chans[want.w].size()))) {
            have = false;  // validated against a plan that is no longer in use
            op_note = "order dropped: its window is not in the plan in use";
        }
        bool brk = in_visit && switch_to != nullptr;
        if (have) {
            want.until = want.on ? stream_now + want.secs : 0;  // every hold has SECONDS (src/control_socket.h)
            if (in_visit && want.on && want.w != cur_w) brk = true;
            if (in_visit && op.rec_c >= 0 && (want.rec_c != op.rec_c || want.w != op.w)) brk = true;  // its capture closes
            const bool new_rec = want.rec_c >= 0 && (want.rec_c != op.rec_c || want.w != op.w);
            op = want;
            op_note.clear();
            if (in_visit && !brk && new_rec) {
                if (remote_now && visit_eng) {
                    visit_eng->record(vid, {{static_cast<uint32_t>(op.rec_c), op.rec_label}});
                    std::fprintf(stderr, "ale-scan: control: recording window %zu channel %ld\n", op.w + 1, op.rec_c + 1);
                } else {
                    op_note = "record: this visit is decoded locally, so nothing is recorded";
                }
            }
        }
        publish(op_state(), remote_now);
        return brk;
    };

    // Is a WWV clock-sync block due at the next cycle's start? (Also when this stream has
    // no counter fix yet, tried at most every 15 min.)
    if (wwv_defer_mins > 0 && plan.wwv_hz != 0) {
        gale::wwv::defer_start(now_unix(), wwv_defer_mins, plan.wwv_every_min, last_wwv, count_retry_at);
        std::fprintf(stderr, "ale-scan: no WWV block for the first %.0f min of this run (--wwv-defer-mins)\n",
                     wwv_defer_mins);
    }
    auto need_count_now = [&] { return !clock_fix.count_valid && now_unix() >= count_retry_at; };
    // A leg can defer a running scanner without disturbing its clock fix, normal
    // interval or retry deadlines. A later deadline stays later. Only the scan
    // cycle consumes the marker, never the dwell loop's frequent due checks.
    const std::string leg_defer = plan_dir.empty() ? "" : plan_dir + "/wwv-defer-leg";
    double leg_defer_until = 0;
    auto wwv_due = [&] {
        if (now_unix() < leg_defer_until) return false;
        if (plan.wwv_hz != 0 && !wwv_live.empty() && !no_wwv && !wwv_rate_fits) {
            static bool said = false;  // a plan switched in has a wwv line the first one had not
            if (!said) std::fprintf(stderr, "ale-scan: no WWV block this run: %s\n", wwv_rate_err.c_str());
            said = true;
            return false;
        }
        return plan.wwv_hz != 0 && !wwv_live.empty() && !no_wwv
               && (now_unix() - last_wwv >= plan.wwv_every_min * 60 || need_count_now()
                   || (wwv_retry_at > 0 && now_unix() >= wwv_retry_at));
    };

    const double WWV_DRAIN_S = 1.5;
    // Shedding of local decoding on a radio (see the visit loop): said at most once a minute.
    std::chrono::steady_clock::time_point shed_said{};
    uint64_t shed_visits = 0;
    for (long cycle = 0; running && (cycles == 0 || cycle < cycles); ++cycle) {

        // ---- clock-sync block on WWV --------------------------------------------
        if ((stop_at > 0 && stream_now >= stop_at) || stop_signal.load()) break;
        struct stat request{};
        if (!leg_defer.empty() && ::stat(leg_defer.c_str(), &request) == 0 && ::unlink(leg_defer.c_str()) == 0) {
            leg_defer_until = request.st_mtime + 30 * 60;
            if (leg_defer_until > now_unix())
                std::fprintf(stderr, "ale-scan: leg WWV deferral (30 min from request)\n");
        }
        // Also when this stream has no counter fix yet (after a start or a stream break):
        // until then words are timed on the host clock. Tried at most every 15 min.
        if (wwv_due()) {
            count_retry_at = now_unix() + 15 * 60;
            // Band: the plan's, or (wwv auto) the strongest WWV carrier right now.
            double band_hz = plan.wwv_hz;
            if (band_hz < 0) {
                band_hz = 0;
                double best = -999;
                std::string scan;
                for (double b : wwv_bands) {
                    double sb;
                    double cn0 = wwv_cn0(*src, plan.rate, b, BLOCK, sb);
                    // Count a band only if both 100 Hz sidebands stand out: WWV, not a spur.
                    bool wwv = sb >= WWV_MIN_SIDEBAND_DB;
                    char t[64];
                    std::snprintf(t, sizeof t, " %.1f MHz %.0f%s", b / 1e6, cn0, wwv ? "" : " (no 100 Hz: not WWV)");
                    scan += t;
                    if (wwv && cn0 > best) { best = cn0; band_hz = b; }
                }
                std::fprintf(stderr, "ale-scan: WWV band scan, C/N0 dB-Hz:%s\n", scan.c_str());
                if (FILE* h = std::fopen((wwv_dir + "/band_scan.log").c_str(), "a")) {
                    std::fprintf(h, "%s%s\n", gale::utc_string(now_unix()).c_str(), scan.c_str());
                    std::fclose(h);
                }
                if (best < wwv_min_cn0) {
                    std::fprintf(stderr, "ale-scan: no WWV band above %.0f dB-Hz; clock sync skipped this time\n", wwv_min_cn0);
                    last_wwv = now_unix() - plan.wwv_every_min * 60 + 15 * 60;  // try again in 15 min
                    band_hz = 0;
                }
            }
          if (band_hz > 0) {
            publish("wwv", false);
            // The decoders finish the last visit's audio before the retune, at most
            // WWV_DRAIN_S (the schedule comes first); nothing is decoded here during the
            // block (the clock comes first), and what is left is decoded after it.
            if (!local_dec->wait_for([&] { return local_dec->idle_locked(); }, WWV_DRAIN_S))
                std::fprintf(stderr, "ale-scan: WWV block: local decoding %.1f s behind: finished after the block\n",
                             local_dec->behind_s());
            local_dec->pause(true);
            // WWV sits at +100 kHz in the stream, as phoenix-wwv expects. The stream is
            // decimated here to WWV_RATE so wwv_live's own FIRs stay cheap on a small CPU,
            // and written sample-exact (lost samples arrive as zero fill from the source).
            double center = band_hz - 100e3;
            // ALE goes on during the clock sync: every plan channel inside the WWV tuning
            // span is channelized from the same stream and decoded on the engine, as one
            // long visit (window number plan.windows.size() + 1). Built before the tune:
            // designing their filters takes about a second, and done after the first read
            // it put the reader behind from the start.
            std::vector<std::unique_ptr<gale::Channel>> wch;
            {
                std::vector<double> dials;
                for (auto& win : plan.windows)
                    for (double d : win.dials_hz)
                        if (std::fabs(d + gale::Channel::CENTER_HZ - center) + 1500.0 <= plan.bw_khz * 500.0
                            && std::find(dials.begin(), dials.end(), d) == dials.end())
                            dials.push_back(d);
                for (double d : dials) wch.push_back(std::make_unique<gale::Channel>(plan.rate, center, d));
            }
            // What the engine had not finished is decoded here before the block, not in it.
            check_lost(0);
            if (!tune_riding(*src, center, err)) {
                if (stop_signal.load()) break;
                std::fprintf(stderr, "ale-scan: %s\n", err.c_str());
                return 1;
            }
            double mins = wwv_blocks == 0 ? std::max(plan.wwv_mins, wwv_first_mins) : plan.wwv_mins;
            gale::WwvDecimator dec(plan.rate, WWV_RATE);
            if (!src->read(blk, BLOCK)) break;
            // UTC of the first decimated sample, for wwv_live --anchor-in.
            double anchor = blk.unix_first + dec.delay_in() / plan.rate;
            // The first block after a retune can be stamped from a timeline that has
            // only a few blocks behind it (one late USB transfer: fixes 0.27 and 0.40 s
            // off). Its sample number is kept so the fix can be moved onto the timeline
            // as it stands when the fix arrives.
            const uint64_t anchor_num = blk.num;
            std::string anchor_path = wwv_dir + "/anchor.json";
            if (FILE* a = std::fopen(anchor_path.c_str(), "w")) {
                std::fprintf(a, "{\"source\": \"ale-scan\", \"in_sample0_unix\": %.6f, \"hold_s\": 0.0}\n", anchor);
                std::fclose(a);
            }
            const std::string log_path = wwv_dir + "/wwv_live.log";
            long log_start = 0;
            if (FILE* lf = std::fopen(log_path.c_str(), "a")) { std::fseek(lf, 0, SEEK_END); log_start = std::ftell(lf); std::fclose(lf); }
            char cmd[4096];
            std::snprintf(cmd, sizeof cmd,
                          "%s -f s16 -r %d -s 100000 -g 32 --band-khz %.0f --anchor-in %s %s >> %s 2>&1",
                          wwv_live.c_str(), WWV_RATE, band_hz / 1e3, anchor_path.c_str(), wwv_args.c_str(),
                          log_path.c_str());
            std::fprintf(stderr, "ale-scan: WWV %.0f kHz for up to %.0f min (ends on CONFIRMED): %s\n",
                         band_hz / 1e3, mins, cmd);
            FILE* p = popen(cmd, "w");
            if (!p) { std::perror("ale-scan: wwv_live"); return 1; }
            uint32_t wvid = ++visit_id;
            const ClockFix wclk = clock_fix.for_block(blk.unix_first, blk.num, plan.rate);
            // The clock comes first. The ALE channels go to the engine or nowhere: Gangleri
            // cannot decode them and feed wwv_live in real time, and nothing is decoded here
            // during the block (the engine's unfinished visits wait for its end). An engine
            // that is not there at the start, or is lost during the block, sheds them for the
            // rest of it: no reattach, which once met a stalling link and broke the block.
            bool wremote = !wch.empty() && engine && engine->up()
                           && engine->visit(wvid, static_cast<uint32_t>(plan.windows.size() + 1), plan.rate,
                                            blk.unix_first, false, wclk, wch, false);
            if (wch.empty() || wremote)
                std::fprintf(stderr, "ale-scan: WWV block: %zu ALE channel(s) decoded alongside on the engine\n",
                             wch.size());
            else
                std::fprintf(stderr, "ale-scan: WWV block: no engine: the %zu ALE channel(s) are shed for this block "
                                     "(the clock comes first)\n", wch.size());
            std::vector<std::vector<int16_t>> waudio(wch.size());
            double need_s = mins * 60, got_s = 0, next_poll = 1.0, behind_s = 0;
            size_t filled = 0;
            bool confirmed = false;
            std::vector<int16_t> out;
            std::string partial;
            do {
                filled += blk.filled;
                out.clear();
                if (!wremote) {
                    dec.process(blk.iq, out);
                } else {
                    // The decimation for wwv_live runs in the pool beside the channels. One
                    // after the other, 7 channels took the loop past real time: the reader
                    // sat 2 s behind, samples were dropped and the sync could not lock.
                    const size_t n = blk.iq.size() / 2;
                    iq.resize(n);
                    const float k = 1.0f / 32768.0f;
                    for (size_t i = 0; i < n; ++i) iq[i] = gale::cf(blk.iq[2 * i] * k, blk.iq[2 * i + 1] * k);
                    std::vector<std::function<void()>> tasks;
                    tasks.push_back([&dec, &blk, &out] { dec.process(blk.iq, out); });
                    for (size_t c = 0; c < wch.size(); ++c) {
                        gale::Channel* ch = wch[c].get();
                        std::vector<int16_t>* a = &waudio[c];
                        tasks.push_back([ch, a, &iq, n] { a->clear(); ch->process(iq.data(), n, *a); });
                    }
                    pool.run(tasks);
                }
                if (!out.empty() && std::fwrite(out.data(), 2, out.size(), p) != out.size()) break;
                if (pub_dirty) try_publish();  // "wwv" lands even if its first try found the lock taken
                // The clock sync comes first: if the reader stays more than a second behind
                // the radio for 5 s, the ALE channels are dropped for the rest of this block.
                {
                    const double behind = now_unix() - (blk.unix_first + blk.iq.size() / 2 / plan.rate);
                    if (behind > 1.0) behind_s += blk.iq.size() / 2 / plan.rate; else behind_s = 0;
                    if (wremote && behind_s >= 5.0) {
                        std::fprintf(stderr, "ale-scan: WWV block: reader %.1f s behind the radio: the %zu ALE channel(s) "
                                             "are dropped for this block\n", behind, wch.size());
                        engine->end(wvid);
                        wremote = false;
                    }
                }
                if (wremote) {
                    size_t m = waudio[0].size();
                    for (auto& a : waudio) m = std::min(m, a.size());
                    if (!engine->audio(wvid, waudio, m, blk.gap_before)) {
                        wremote = false;
                        std::fprintf(stderr, "ale-scan: WWV block: engine link lost: the %zu ALE channel(s) are shed "
                                             "for the rest of this block; clock sync goes on\n", wch.size());
                    }
                }
                got_s += blk.iq.size() / 2 / plan.rate;
                if (blk.gap_before) {
                    // wwv_live times the stream from the anchor sample, so past a break
                    // its fixes are off by the samples missing: end the block on the
                    // first break (it re-triggered on every block once, for 25 min).
                    // The counter epoch goes only when the count itself restarted.
                    // A break before the anchor block (from before the tune) is no break.
                    if (blk.count_reset) clock_fix.count_valid = false;
                    if (blk.num != anchor_num) {
                        std::fprintf(stderr, "ale-scan: WWV stream broken (%s): block ended\n",
                                     blk.count_reset ? "sample count restarted" : "samples lost or skipped");
                        break;
                    }
                }
                if (got_s >= next_poll) {  // read wwv_live's new log lines for a CLOCK result
                    next_poll = got_s + 1.0;
                    if (FILE* lf = std::fopen(log_path.c_str(), "r")) {
                        std::fseek(lf, log_start, SEEK_SET);
                        char buf[8192];
                        size_t r;
                        while ((r = std::fread(buf, 1, sizeof buf, lf)) > 0) {
                            log_start += static_cast<long>(r);
                            partial.append(buf, r);
                        }
                        std::fclose(lf);
                        size_t nl;
                        while ((nl = partial.find('\n')) != std::string::npos) {
                            std::string line = partial.substr(0, nl);
                            partial.erase(0, nl + 1);
                            ClockFix f;
                            if (parse_clock_line(line, f)) {
                                if (f.band_khz == 0) f.band_khz = static_cast<int>(band_hz / 1e3);
                                // On the counter: wwv_live timed the stream from the anchor sample, so
                                // UTC of stream sample anchor_num = its host stamp + the offset found.
                                const double utc_anchor = anchor - dec.delay_in() / plan.rate + f.offset_s;
                                f.count_ppm = clock_fix.count_ppm;
                                double count_err_ms = 0, count_hours = 0;
                                if (clock_fix.count_valid) {
                                    const double span = static_cast<double>(static_cast<int64_t>(anchor_num - clock_fix.num_ref)) / plan.rate;
                                    count_err_ms = (utc_anchor - clock_fix.utc_of(anchor_num, plan.rate)) * 1e3;
                                    count_hours = span / 3600;
                                    const double ppm = clock_fix.count_ppm + count_err_ms * 1e-3 / span * 1e6;
                                    std::fprintf(stderr, "ale-scan: counter timebase was off by %+.2f ms after %.2f h "
                                                         "(sample clock %+.3f ppm)\n", count_err_ms, count_hours, ppm);
                                    if (span >= 600 && std::fabs(ppm) <= 5) f.count_ppm = ppm;
                                    else std::fprintf(stderr, "ale-scan: that rate is not a TCXO's or the span is short: "
                                                              "keeping %+.3f ppm\n", clock_fix.count_ppm);
                                }
                                f.count_valid = true;
                                f.num_ref = anchor_num;
                                f.utc_ref = utc_anchor;
                                double t_now;
                                if (src->time_of(anchor_num, t_now)) {
                                    const double better = t_now + dec.delay_in() / plan.rate;
                                    std::fprintf(stderr, "ale-scan: WWV anchor re-timed by %+.1f ms\n",
                                                 (better - anchor) * 1e3);
                                    f.offset_s += anchor - better;
                                }
                                update_drift(f, clock_fix);
                                std::fprintf(stderr, "ale-scan: clock drift %+.2f ms/h\n", f.drift * 3.6e6);
                                clock_fix = f;
                                save_clock(clock_path, f);
                                // Every CLOCK result, with its band, for comparing blocks.
                                if (FILE* h = std::fopen((wwv_dir + "/clock_history.jsonl").c_str(), "a")) {
                                    std::fprintf(h, "{\"block\":%ld,\"band_khz\":%d,\"utc_minus_anchor_s\":%.6f,\"sigma_ms\":%.1f,\"t_unix\":%.3f,"
                                                    "\"count_err_ms\":%.3f,\"count_hours\":%.3f,\"count_ppm\":%.4f}\n",
                                                 wwv_blocks + 1, f.band_khz, f.offset_s, f.sigma_ms, f.t_unix,
                                                 count_err_ms, count_hours, f.count_ppm);
                                    std::fclose(h);
                                }
                                confirmed = true;
                                std::fprintf(stderr, "ale-scan: WWV CONFIRMED: clock offset %+.3f ms, sigma %.1f ms\n",
                                             f.offset_s * 1e3, f.sigma_ms);
                            }
                        }
                    }
                }
            } while (!confirmed && got_s < need_s && !stop_signal.load() && src->read(blk, BLOCK));
            int rc = pclose(p);
            if (wremote) engine->end(wvid);
            last_wwv = now_unix();
            ++wwv_blocks;
            std::fprintf(stderr, "ale-scan: WWV block done (%.1f MHz, %.0f s, %zu samples filled, %s, exit %d)\n",
                         band_hz / 1e6, got_s, filled, confirmed ? "confirmed" : "NOT confirmed", rc);
            if (confirmed) {
                wwv_retry_at = 0;
                wwv_retry_s = wwv_retry_mins * 60;
            } else {
                wwv_retry_s = std::min(wwv_retry_s, plan.wwv_every_min * 60);
                wwv_retry_at = last_wwv + wwv_retry_s;
                std::fprintf(stderr, "ale-scan: WWV not confirmed: next try in %.1f min\n", wwv_retry_s / 60);
                wwv_retry_s = std::min(wwv_retry_s * 2, plan.wwv_every_min * 60);
            }
            local_dec->pause(false);
            publish(op_state(), false);
          }
        }

        // ---- ALE windows ----------------------------------------------------------
        // A held visit ends the cycle (below), so a hold goes back through the cycle's start.
        for (size_t w = 0; w < plan.windows.size() && running && !(stop_at > 0 && stream_now >= stop_at) && !stop_signal.load();
             ++w) {
            if (ctl) {
                if (ctl->pending.load(std::memory_order_acquire)) take_orders(false, w, 0, false);
                if (op.on && op.until > 0 && stream_now >= op.until) {
                    op = HoldState{};
                    publish(op_state(), false);
                }
                std::unique_lock<std::mutex> swap_lk;
                if (switch_to) swap_lk = std::unique_lock<std::mutex>(ctl->m, std::try_to_lock);
                if (switch_to && swap_lk.owns_lock()) {  // not now if the control thread has the lock: next visit
                    // Between visits: the radio, its sample count and the WWV clock fix
                    // (clock_fix, last_wwv) are left exactly as they are. The old plan's
                    // channels go to the control thread to be freed.
                    auto old = std::make_unique<Prepared>();
                    old->plan = std::move(plan);
                    old->chans = std::move(chans);
                    plan = std::move(switch_to->plan);
                    set_word_services(plan);
                    chans = std::move(switch_to->chans);
                    total = switch_to->total;
                    lna_extra.assign(plan.windows.size(), 0);
                    quiet_visits.assign(plan.windows.size(), 0);
                    op = HoldState{};
                    op_note = "plan " + switch_to->view->name + " in use";
                    ctl->pub.view = switch_to->view;
                    ++ctl->pub.plan_switches;
                    if (!ctl->next) ctl->switch_pending = false;  // unless another plan came since
                    ctl->retired = std::move(old);
                    swap_lk.unlock();
                    std::fprintf(stderr, "ale-scan: control: plan %s in use: %zu channels in %zu windows; clock fix kept\n",
                                 switch_to->view->name.c_str(), total, plan.windows.size());
                    switch_to.reset();
                    publish(op_state(), false);
                    break;  // to the cycle's start, on the new plan
                }
                if (swap_lk.owns_lock()) swap_lk.unlock();
                if (op.on) w = op.w;
            }
            const Window& win = plan.windows[w];
            auto& wch = chans[w];
            if (cat_src) {
                const auto now = SteadyClock::now();
                if (cat_tuned) cat_iv.push_back(std::chrono::duration<double>(now - cat_last_tune).count());
                cat_last_tune = now;
                cat_tuned = true;
                cat_slot_end = cat_clock.begin(std::chrono::duration<double>(now.time_since_epoch()).count(), cat_prev_held);
                if (now - cat_minute_from >= std::chrono::seconds(60)) {
                    std::vector<double> iv = cat_iv;
                    std::sort(iv.begin(), iv.end());
                    const unsigned long long wn = words_printed.load();
                    std::fprintf(stderr, "ale-scan: cat-audio: last %.0f s to %s: %llu visits, interval p50 %.0f ms max "
                                 "%.0f ms (Td %.0f ms), %llu held past their listen by ALE activity, %llu words\n",
                                 std::chrono::duration<double>(now - cat_minute_from).count(),
                                 gale::utc_string(gale::now_unix()).c_str(), cat_min_visits,
                                 iv.empty() ? 0.0 : iv[iv.size() / 2] * 1e3, iv.empty() ? 0.0 : iv.back() * 1e3,
                                 cat_td * 1e3, cat_min_held, wn - cat_words_from);
                    cat_iv.clear();
                    cat_min_visits = cat_min_held = 0;
                    cat_words_from = wn;
                    cat_minute_from = now;
                }
            }
            // A refused retune is ridden through on the SDR sources (main's tune_riding). The cat-audio tune is a CAT
            // command on the visit clock: it is not retried, and its failure ends the scan as before.
            if (cat_src) {
                if (!src->tune(win.center_hz, err, lna_extra[w])) {
                    cat_error(err.rfind("cat-audio: ", 0) == 0 ? err.substr(11) : err);
                    return 1;
                }
            } else if (!tune_riding(*src, win.center_hz, err, lna_extra[w])) {
                if (stop_signal.load()) break;
                std::fprintf(stderr, "ale-scan: %s\n", err.c_str());
                return 1;
            }
            // The audio this visit hears: the plan's dwell, or on cat-audio its slot of the visit clock less what came
            // before the audio it keeps: the late start, this tune's CAT and the settle (141B: a visit, the switch
            // included, lasts Td). Under one word it is still heard, and counted short.
            double dwell_v = plan.dwell;
            if (cat_src) dwell_v = std::max(cat_slot_end - cat_src->ready_at(), 0.0);
            // On cat-audio the listen is read to the sample (whole audio samples of the channel), not rounded up to
            // a whole block: a visit holds Td. 0: no listen limit (other sources read whole blocks).
            uint64_t listen_n = 0;
            bool cat_held = false;  // ALE activity held this visit past its listen
            if (cat_src) {
                const uint64_t dec = wch.empty() ? 1 : std::max(1u, wch[0]->decimation());
                listen_n = static_cast<uint64_t>(std::ceil(dwell_v * plan.rate));
                listen_n = (listen_n + dec - 1) / dec * dec;
            }
            auto block_for = [&](uint64_t read_n) -> size_t {
                return listen_n && read_n < listen_n ? static_cast<size_t>(std::min<uint64_t>(BLOCK, listen_n - read_n)) : BLOCK;
            };
            const unsigned ovl0 = src->overloads();
            if (!src->read(blk, block_for(0))) {
                if (cat_src) {  // no audio after the tune: not a visit, and the end of the scan
                    cat_lost();
                    running = false;
                }
                break;
            }
            if (cat_src) {  // a visit: the tune and audio after it
                ++cat_visits;
                ++cat_min_visits;
                const double cat_s = cat_src->last_cat_s(), settle = cat_src->ready().after_set_s;
                if (dwell_v < gale::cat::TRW_S) {
                    ++cat_short;
                    std::fprintf(stderr, "ale-scan: cat-audio: visit %llu short: %.0f ms of audio, under one word (Trw "
                                 "%.0f ms): CAT %.0f ms + settle %.0f ms in Td %.0f ms, the tune %.0f ms into its slot\n", cat_visits,
                                 dwell_v * 1e3, gale::cat::TRW_S * 1e3, cat_s * 1e3, settle * 1e3, cat_td * 1e3,
                                 (cat_src->ready_at() - settle - cat_s - cat_clock.slot_start()) * 1e3);
                }
            }
            // Carried to this visit and fixed for it: by the sample counter when it has a fix.
            const ClockFix clk = clock_fix.for_block(blk.unix_first, blk.num, plan.rate);
            gale::WordPlace place0{0, w + 1, blk.unix_first, plan.rate, 0, 0, false};
            const uint32_t vid = ++visit_id;
            check_lost(0);
            if (engine) engine->poll();
            if (overflow) overflow->poll();
            route_tick();
            // The visit's engine: the station's, or the overflow engine while routed there.
            // With every engine able to take it too far behind, the visit is spooled.
            const bool am_win = window_local_only(plan, w);
            Engine* eng = choose(am_win);
            std::string sjob;  // the spool job this visit is written to ("" when not)
            if (spool && !am_win && !spool->broken() && eng && eng->lag_s() > rp.hard_s) {
                sjob = gale::route::SpoolWriter::job_name("v" + std::to_string(vid));
                spool->begin(sjob);
                spool->frame(sjob, gale::proto::VISIT, visit_payload(vid, w + 1, plan.rate, blk.unix_first, false, clk,
                                                                    chan_places(wch), true, false, 0));
                if (verbose)
                    std::fprintf(stderr, "ale-scan: visit %u: every engine %.0f s or more behind: spooled (job %s)\n", vid,
                                 rp.hard_s, sjob.c_str());
                eng = nullptr;
            }
            bool remote = eng && eng->visit(vid, w + 1, plan.rate, blk.unix_first, false, clk, wch);
            if (!remote && sjob.empty()) eng = nullptr;
            visit_eng = eng;
            const bool op_rec_here = op.on && op.w == w && op.rec_c >= 0;
            if (remote && (!plan.record.empty() || op_rec_here)) {
                std::vector<std::pair<uint32_t, std::string>> rec;
                for (size_t c = 0; c < wch.size(); ++c) {
                    auto it = plan.record.find(static_cast<long long>(wch[c]->dial_hz() + 0.5));
                    if (it != plan.record.end()) rec.emplace_back(static_cast<uint32_t>(c), it->second);
                }
                if (op_rec_here) rec.emplace_back(static_cast<uint32_t>(op.rec_c), op.rec_label);  // after the plan's: it wins
                if (!rec.empty()) eng->record(vid, rec);
            }
            // A spooled visit records as it would have: the RECORD goes in the job.
            auto rec_payload = [&](uint32_t id) {
                std::vector<std::pair<uint32_t, std::string>> rec;
                for (size_t c = 0; c < wch.size(); ++c) {
                    auto it = plan.record.find(static_cast<long long>(wch[c]->dial_hz() + 0.5));
                    if (it != plan.record.end()) rec.emplace_back(static_cast<uint32_t>(c), it->second);
                }
                if (op_rec_here) rec.emplace_back(static_cast<uint32_t>(op.rec_c), op.rec_label);
                gale::proto::Out o;
                o.put<uint32_t>(id);
                o.put<uint32_t>(static_cast<uint32_t>(rec.size()));
                for (auto& [c, label] : rec) {
                    o.put<uint32_t>(c);
                    o.put<uint8_t>(static_cast<uint8_t>(std::min<size_t>(label.size(), 255)));
                    o.bytes(label.data(), std::min<size_t>(label.size(), 255));
                }
                return rec.empty() ? std::vector<uint8_t>() : o.b;
            };
            if (!sjob.empty()) {
                auto r = rec_payload(vid);
                if (!r.empty()) spool->frame(sjob, gale::proto::RECORD, r);
            }
            if (ctl) {
                if (op_rec_here && !remote) op_note = "record: this visit is decoded locally, so nothing is recorded";
                ctl->window.store(w + 1, std::memory_order_relaxed);
                ctl->visit_s.store(0, std::memory_order_relaxed);
                ctl->stream_now.store(blk.unix_first, std::memory_order_relaxed);
                publish(op_state(), remote);
            }

            // Local decoders for this visit (fresh: no state carries across a hop), from
            // the start, or from inside it when the engine link breaks. They run on the
            // decode thread (LocalDecoder): this loop only channelizes and hands audio on.
            std::shared_ptr<LocalSet> lset;
            std::vector<gale::WordPlace> places(wch.size(), place0);
            for (size_t c = 0; c < wch.size(); ++c) {
                places[c].dial_hz = wch[c]->dial_hz();
                places[c].decim = wch[c]->decimation();
                places[c].delay_in = wch[c]->delay_in();
            }
            // Decoders here too for a spooled visit: their activity holds the window as on a
            // visit decoded here (a spooled visit ended on radio time alone cut calls in two),
            // and their words come out now; the engine that drains the job adds what this
            // exact-frequency search misses, and the ledger prints each word once.
            if (!remote) lset = local_set(local_offsets, max_fec, places, clk, 0, nullptr, 0, engine.get());
            if (lset && !sjob.empty()) {
                gale::route::SpoolWriter* sw = spool.get();
                const std::string job = sjob;
                lset->tell = [sw, job](double khz, double ut) { sw->note_word(job, khz, ut); };
            }
            bool plan_rec = false;
            for (auto& c : wch) plan_rec = plan_rec || plan.record.count(static_cast<long long>(c->dial_hz() + 0.5));

            std::vector<std::vector<int16_t>> audio(wch.size());
            uint64_t visit_samples = 0, audio_sent = 0;
            // Audio samples of this visit so far; the engine's audio starts at eng_base (> 0
            // when the visit went back to it). While decoding here with an engine configured,
            // the audio since the engine's last acknowledgement is kept for a return to it:
            // the last RESUME_LOOKBACK as the decoders' lead-in, and, for a visit that
            // records, all of it back to the loss (at most MAX_BACKFILL) for the captures.
            uint64_t audio_at = 0, eng_base = 0;
            const uint64_t RESUME_LOOKBACK = 6 * gale::AUDIO_RATE;  // lead-in: a cold decoder misreads the first ~2 s
            const uint64_t MAX_BACKFILL = 600 * gale::AUDIO_RATE;
            std::vector<std::deque<int16_t>> recent(engine || overflow ? wch.size() : 0);
            // With --spool, the last RESUME_LOOKBACK of a visit on an engine, as the lead-in of
            // its rest should that engine fall too far behind and the rest be spooled.
            std::vector<std::deque<int16_t>> tail(spool ? wch.size() : 0);
            bool recent_has_block = false;  // this block's audio is in recent already (a takeover)
            // The stream sample expected next, and the input samples lost short of a whole
            // audio sample (carried, so the audio timeline never drifts from the stream's).
            uint64_t next_num = blk.num, lost_carry = 0;
            const unsigned decim = wch.empty() ? 1 : wch[0]->decimation();
            bool gap = false;
            int peak = 0;  // largest |I| or |Q| this visit: ADC headroom
            double rtl_sumsq = 0;     // the RTL-SDR's gain rule: I and Q squared, summed over the visit
            uint64_t rtl_values = 0;
            uint64_t lost_audio_total = 0;
            // Where this visit's audio holds zeros for lost samples (index, samples): a
            // return to the engine tells it of those inside the audio it sends again.
            std::deque<std::pair<uint64_t, uint64_t>> vlosses;
            const double LOCAL_MAX_BEHIND_S = 300;
            const bool src_live = src->live();
            uint64_t cap_from = 0;  // after a return to the engine: no lag cap until its ACKs pass this
            int64_t known_act = -1;  // audio sample of the last ALE activity the engine reported (-1: none)
            uint64_t decide_from = 0;  // after a return to the engine: its ACKs must pass this first
            uint64_t shed_from = UINT64_MAX;  // local decoding shed from this audio sample (UINT64_MAX: not)
            for (bool first = true;; first = false) {
                if (!first && !src->read(blk, block_for(visit_samples))) {
                    cat_lost();
                    running = false;
                    break;
                }
                stream_now = blk.unix_first;
                // Samples the radio queue skipped (a reader that fell behind): the visit's
                // audio timeline moves on by them, as zeros recorded as lost, so audio
                // sample k of the visit stays stream sample num0 + k * decim.
                uint64_t lost_audio = 0;
                if (!first && !blk.count_reset && blk.num > next_num) {
                    lost_carry += blk.num - next_num;
                    lost_audio = lost_carry / decim;
                    lost_carry %= decim;
                }
                if (blk.gap_before) {
                    // The counter no longer runs on from the fix only when it restarted.
                    if (blk.count_reset) clock_fix.count_valid = false;
                    gap = true;
                    for (auto& p : places) p.gap = true;
                    if (lset) local_dec->post_gap(lset);
                }
                size_t n = blk.iq.size() / 2;
                next_num = blk.num + n;
                // A block that is all zero fill is not filtered: its audio is zeros, lost,
                // and a reader behind the radio gets through it at once.
                const bool all_fill = n > 0 && blk.filled == n && n % decim == 0;
                const uint64_t fill_audio = all_fill ? 0 : (blk.filled + decim / 2) / decim;
                std::vector<std::function<void()>> tasks;
                if (!all_fill) {
                    iq.resize(n);
                    const float k = 1.0f / 32768.0f;
                    for (size_t i = 0; i < n; ++i) {
                        int16_t a = blk.iq[2 * i], b = blk.iq[2 * i + 1];
                        int m = std::max(std::abs(static_cast<int>(a)), std::abs(static_cast<int>(b)));
                        if (m > peak) peak = m;
                        iq[i] = gale::cf(a * k, b * k);
                    }
                    if (rtl_src) {
                        rtl_sumsq += gale::rtl::sum_squares(blk.iq);
                        rtl_values += blk.iq.size();
                    }
                    for (size_t c = 0; c < wch.size(); ++c) {
                        gale::Channel* ch = wch[c].get();
                        std::vector<int16_t>* a = &audio[c];
                        tasks.push_back([ch, a, &iq, n] {
                            a->clear();
                            ch->process(iq.data(), n, *a);
                        });
                    }
                    pool.run(tasks);
                } else {
                    for (size_t c = 0; c < wch.size(); ++c) {
                        audio[c].clear();
                        wch[c]->skip(n, audio[c]);
                    }
                    lost_audio += n / decim;
                }
                visit_samples += n;
                double vis_s = visit_samples / plan.rate;

                double last_act_s = -1e9;
                const bool op_here = op.on && op.w == w;  // an operator hold: dwell and quiet do not end the visit
                size_t m = all_fill ? 0 : audio[0].size();
                if (!all_fill)
                    for (auto& a : audio) m = std::min(m, a.size());  // channels decimate in step
                lost_audio_total += lost_audio + fill_audio;
                if (lost_audio) vlosses.emplace_back(audio_at, lost_audio);
                if (fill_audio) vlosses.emplace_back(audio_at + lost_audio, fill_audio);
                while (!vlosses.empty() && vlosses.front().first + vlosses.front().second + MAX_BACKFILL < audio_at)
                    vlosses.pop_front();
                if (lost_audio + fill_audio && verbose)
                    std::fprintf(stderr, "ale-scan: visit %u: %.3f s of audio lost at %.3f s\n",
                                 vid, (lost_audio + fill_audio) / static_cast<double>(gale::AUDIO_RATE),
                                 audio_at / static_cast<double>(gale::AUDIO_RATE));
                if (!sjob.empty()) {
                    // Spooled: the frames an engine would have had, to disk.
                    auto loss = [&](size_t n, uint8_t kind) {
                        gale::proto::Out o;
                        o.put<uint32_t>(vid);
                        o.put<uint32_t>(static_cast<uint32_t>(n));
                        o.put<uint8_t>(kind);
                        spool->frame(sjob, gale::proto::LOSS, o.b);
                    };
                    if (lost_audio) loss(lost_audio, gale::proto::LOSS_SKIPPED);
                    if (fill_audio) loss(fill_audio, gale::proto::LOSS_IN_NEXT);
                    if (m) spool->frame(sjob, gale::proto::AUDIO, audio_payload(vid, audio, 0, m, gap, false));
                }
                if (remote) {
                    // Each is kept for a takeover before it is sent, so all three are tried.
                    bool ok = true;
                    if (lost_audio) ok = eng->loss(vid, lost_audio, gale::proto::LOSS_SKIPPED, wch.size(), gap) && ok;
                    if (fill_audio) ok = eng->loss(vid, fill_audio, gale::proto::LOSS_IN_NEXT, wch.size(), gap) && ok;
                    if (m) ok = eng->audio(vid, audio, m, gap) && ok;
                    if (ok) route_tick();  // the backlog, sampled every block (a held visit runs for an hour)
                    if (ok && spool) {
                        for (size_t c = 0; c < tail.size(); ++c) {
                            tail[c].insert(tail[c].end(), lost_audio, 0);
                            tail[c].insert(tail[c].end(), audio[c].begin(), audio[c].begin() + static_cast<long>(m));
                            while (tail[c].size() > RESUME_LOOKBACK) tail[c].pop_front();
                        }
                        // Its engine has fallen too far behind to keep it live: the rest of the
                        // visit is spooled, from RESUME_LOOKBACK before here, and that engine
                        // finishes what it has.
                        if (!am_win && eng->lag_s() > rp.hard_s && !wch.empty() && !spool->broken()) {
                            const uint64_t lead = tail[0].size(), from = audio_at + lost_audio + m - lead;
                            const double t_from = places[0].visit_t0 + static_cast<double>(from) * places[0].decim / plan.rate;
                            // Words split at the move: those ending a word's length before it are
                            // the engine's (it has their audio), later ones the job's (the engine's
                            // end of stream cuts them short).
                            const double lw = gale::FreqShift::DELAY + gale::WORD_SAMPLES + gale::WORD_SAMPLES / 2;
                            const uint64_t at = audio_at + lost_audio + m;
                            const double clk_off = clk.valid ? clk.offset_s : 0;
                            auto t_of = [&](double s8) {
                                return places[0].visit_t0 + (s8 * places[0].decim - places[0].delay_in) / plan.rate + clk_off;
                            };
                            const double t_cut = t_of(std::max(0.0, static_cast<double>(at) - lw));
                            eng->resume_cut(t_cut, t_of(static_cast<double>(at)) + 2.0);
                            eng->end(vid);
                            remote = false;
                            visit_eng = nullptr;
                            sjob = gale::route::SpoolWriter::job_name("v" + std::to_string(vid));
                            spool->begin(sjob);
                            spool->frame(sjob, gale::proto::VISIT, visit_payload(vid, w + 1, plan.rate, t_from, gap, clk,
                                                                                chan_places(wch), true, true, from));
                            {
                                gale::proto::Out c;
                                c.put<double>(t_cut);
                                spool->frame(sjob, gale::route::SPOOL_CUT, c.b);
                            }
                            auto r = rec_payload(vid);
                            if (!r.empty()) spool->frame(sjob, gale::proto::RECORD, r);
                            std::vector<std::vector<int16_t>> back(tail.size());
                            for (size_t c = 0; c < tail.size(); ++c) back[c].assign(tail[c].begin(), tail[c].end());
                            // In frames the size of a block, as the visit's own audio goes: decoders
                            // settle a word per push, so one long push reads differently.
                            const size_t step = std::max<size_t>(m ? m : static_cast<size_t>(BLOCK / decim), 1);
                            for (size_t k = 0; k < lead; k += step)
                                spool->frame(sjob, gale::proto::AUDIO,
                                             audio_payload(vid, back, k, std::min<size_t>(step, lead - k), gap, false));
                            for (auto& q : tail) q.clear();
                            // From here, decoders here hold the window, as on a spooled visit,
                            // from the same lead-in; the words that ended before the move are the
                            // engine's.
                            lset = local_set(local_offsets, max_fec, places, clk, from, eng, at, engine.get());
                            {
                                gale::route::SpoolWriter* sw = spool.get();
                                const std::string job = sjob;
                                lset->tell = [sw, job](double khz, double ut) { sw->note_word(job, khz, ut); };
                            }
                            for (size_t k = 0; k < lead; k += step) {
                                std::vector<std::vector<int16_t>> part(back.size());
                                const size_t len = std::min<size_t>(step, lead - k);
                                for (size_t c = 0; c < back.size(); ++c)
                                    part[c].assign(back[c].begin() + static_cast<long>(k), back[c].begin() + static_cast<long>(k + len));
                                local_dec->post_audio(lset, part, len);
                            }
                            std::fprintf(stderr, "ale-scan: visit %u: its engine %s is %.0f s behind: the rest of the visit "
                                                 "from %.1f s is spooled (job %s)\n", vid, eng->addr().c_str(), eng->lag_s(),
                                         from / static_cast<double>(gale::AUDIO_RATE), sjob.c_str());
                            eng = nullptr;
                        }
                    }
                    if (!ok) {
                        // Link lost: this visit goes on here, from what the engine had not
                        // finished (that includes this block), on the decode thread.
                        recent_has_block = engine_lost(eng, vid, &places, &clk, &lset, &recent);
                        remote = false;
                        visit_eng = nullptr;
                        if (!lset) {
                            lset = local_set(local_offsets, max_fec, places, clk, audio_at, nullptr, 0, engine.get());
                            if (lost_audio) local_dec->post_zeros(lset, lost_audio);
                            if (m) local_dec->post_audio(lset, audio, m, fill_audio);
                        }
                    }
                } else {
                    // On a radio, decoding here that trails by more than LOCAL_MAX_BEHIND_S
                    // (the engine gone for long, on a CPU that cannot decode in real time)
                    // sheds audio rather than grow without bound: the decoders stop here and
                    // start again from the audio in hand once half of it is done. The radio
                    // never waits. Said at most once a minute, with a count.
                    const double behind = local_dec->behind_s();
                    if (src_live && lset && behind > LOCAL_MAX_BEHIND_S) {
                        ++shed_visits;
                        const auto now = std::chrono::steady_clock::now();
                        if (now - shed_said > std::chrono::seconds(60)) {
                            std::fprintf(stderr, "ale-scan: visit %u: local decoding %.0f s behind: audio from %.1f s of "
                                                 "the visit is not decoded until it catches up (%llu visit(s) shed since "
                                                 "the last such line)\n", vid, behind,
                                         audio_at / static_cast<double>(gale::AUDIO_RATE),
                                         static_cast<unsigned long long>(shed_visits));
                            shed_said = now;
                            shed_visits = 0;
                        }
                        local_dec->post_finish(lset);
                        lset.reset();
                        shed_from = audio_at;
                    } else if (!lset && shed_from != UINT64_MAX && behind < LOCAL_MAX_BEHIND_S / 2) {
                        std::fprintf(stderr, "ale-scan: visit %u: local decoding again from %.1f s of the visit (%.1f s "
                                             "not decoded)\n", vid, audio_at / static_cast<double>(gale::AUDIO_RATE),
                                     (audio_at - shed_from) / static_cast<double>(gale::AUDIO_RATE));
                        lset = local_set(local_offsets, max_fec, places, clk, audio_at, nullptr, 0, engine.get());
                        shed_from = UINT64_MAX;
                    }
                    if (lset) {
                        if (lost_audio) local_dec->post_zeros(lset, lost_audio);
                        if (m) local_dec->post_audio(lset, audio, m, fill_audio);
                    }
                    // A file has no radio to hold up: its reader keeps the decoders in step,
                    // waiting for each block, so nothing is ever shed (read as fast as it
                    // goes, it ran 300 s ahead and every later visit was shed: a 10-minute
                    // replay gave 232 of 440 words) and a visit ends where they decided it
                    // (a 30 s lead let it end up to 30 s past their quiet point, mid-call:
                    // 432 of 440).
                    if (!src_live) {
                        LocalDecoder* ld = local_dec.get();
                        while (!ld->wait_for([ld] { return ld->idle_locked(); }, 1.0)) {}
                    }
                }
                audio_at += lost_audio + m;
                if (!remote && sjob.empty() && (engine || overflow)) {
                    const bool rec_now = plan_rec || (op.on && op.w == w && op.rec_c >= 0);
                    check_lost(vid);
                    if (engine) engine->poll();
                    if (overflow) overflow->poll();
                    route_tick();
                    Engine* back = choose(am_win);
                    const uint64_t keep = rec_now && (!back || back->can_resume()) ? MAX_BACKFILL : RESUME_LOOKBACK;
                    if (!recent_has_block)
                        for (size_t c = 0; c < recent.size(); ++c) {
                            recent[c].insert(recent[c].end(), lost_audio, 0);
                            recent[c].insert(recent[c].end(), audio[c].begin(), audio[c].begin() + static_cast<long>(m));
                        }
                    recent_has_block = false;
                    for (auto& q : recent)
                        while (q.size() > keep) q.pop_front();
                    // The engine answered again: the rest of this visit goes to it, from
                    // RESUME_LOOKBACK before here (a visit that records: from the loss, for
                    // its captures). What was decoded here is finished here, on the decode
                    // thread, however far behind it is: the cut (resume_cut) splits the words,
                    // those ending in the audio decoded here from the engine's. Only with the
                    // lead-in in hand.
                    if (back && !wch.empty() && recent[0].size() >= RESUME_LOOKBACK) {
                        const uint64_t from = audio_at - recent[0].size();
                        const uint64_t lead = std::min<uint64_t>(RESUME_LOOKBACK, recent[0].size());
                        const uint64_t lead_from = audio_at - lead;
                        const bool backfill = back->can_resume() && lead_from > from;
                        const uint64_t send_from = backfill ? from : lead_from;
                        const double t_from = places[0].visit_t0 + static_cast<double>(send_from) * places[0].decim / plan.rate;
                        // Here, every word that ended a word's length before audio_at was printed
                        // (the takeover's rule in local_rx, the other way round).
                        const double lw = gale::FreqShift::DELAY + gale::WORD_SAMPLES + gale::WORD_SAMPLES / 2;
                        const double cut_s8 = std::max(0.0, static_cast<double>(audio_at) - lw);
                        const double clk_off = clk.valid ? clk.offset_s : 0;
                        back->resume_cut(places[0].visit_t0 + (static_cast<double>(send_from) * places[0].decim
                                                               - places[0].delay_in) / plan.rate + clk_off - 0.05,
                                         places[0].visit_t0 + (cut_s8 * places[0].decim - places[0].delay_in) / plan.rate
                                             + clk_off);
                        bool ok = back->visit(vid, w + 1, plan.rate, t_from, gap, clk, wch, true, send_from, true);
                        std::vector<std::pair<uint32_t, std::string>> rec;
                        for (size_t c = 0; ok && c < wch.size(); ++c) {
                            auto it = plan.record.find(static_cast<long long>(wch[c]->dial_hz() + 0.5));
                            if (it != plan.record.end()) rec.emplace_back(static_cast<uint32_t>(c), it->second);
                        }
                        if (op_rec_here) rec.emplace_back(static_cast<uint32_t>(op.rec_c), op.rec_label);
                        if (ok && !rec.empty()) ok = back->record(vid, rec);
                        // In frames the size of a block, as the visit's own audio goes: the
                        // engine's decoders settle a word per push, so one 6 s push reads
                        // differently from the same audio in blocks. Backfill (not decoded
                        // there) in larger frames.
                        const size_t step = std::max<size_t>(m ? m : static_cast<size_t>(BLOCK / decim), 1);
                        std::vector<std::vector<int16_t>> chunk(recent.size());
                        const uint64_t skip0 = send_from - from;
                        for (uint64_t k = skip0; ok && k < recent[0].size();) {
                            const bool bf = from + k < lead_from;
                            const uint64_t lim = bf ? lead_from - from : recent[0].size();
                            size_t len = static_cast<size_t>(std::min<uint64_t>(bf ? 50 * step : step, lim - k));
                            // A loss inside: the frame starts at it (or ends before it), and
                            // the engine is told how much of the frame is fill.
                            const uint64_t at = from + k;
                            uint64_t fill = 0;
                            for (auto& l : vlosses) {
                                if (l.first <= at && at < l.first + l.second) fill = std::max(fill, l.first + l.second - at);
                                else if (l.first > at && l.first < at + len) len = static_cast<size_t>(l.first - at);
                            }
                            if (fill) ok = back->loss(vid, static_cast<size_t>(std::min<uint64_t>(fill, len)),
                                                        gale::proto::LOSS_IN_NEXT, wch.size(), gap);
                            for (size_t c = 0; c < recent.size(); ++c)
                                chunk[c].assign(recent[c].begin() + static_cast<long>(k),
                                               recent[c].begin() + static_cast<long>(k + len));
                            ok = ok && back->audio(vid, chunk, len, gap, bf);
                            k += len;
                        }
                        if (ok) {
                            if (lset) known_act = std::max<int64_t>(known_act, lset->last_act.load());
                            local_dec->post_finish(lset);
                            lset.reset();
                            shed_from = UINT64_MAX;
                            eng_base = send_from;
                            decide_from = audio_at;
                            cap_from = audio_at + RESUME_LOOKBACK;
                            remote = true;
                            eng = back;
                            visit_eng = eng;
                            for (auto& q : recent) q.clear();
                            std::fprintf(stderr, "ale-scan: visit %u: back on %s at %.1f s of the visit (its audio "
                                                 "from %.1f s%s)\n", vid,
                                         back == overflow.get() ? "the overflow engine" : "the engine",
                                         audio_at / static_cast<double>(gale::AUDIO_RATE),
                                         lead_from / static_cast<double>(gale::AUDIO_RATE),
                                         backfill ? (", for its captures from " + fmt_num(from / static_cast<double>(gale::AUDIO_RATE), "%.1f") + " s").c_str() : "");
                            if (ctl) publish(op_state(), true);
                        } else if (back->lost()) {
                            engine_lost(back, vid, nullptr, nullptr, nullptr, nullptr);  // this visit goes on here as it was
                        }
                    }
                }
                if (remote) {
                    audio_sent += m;
                    // Decide on the engine's own timeline (what it has acked), without
                    // waiting: a round trip per block would stall the radio. The engine
                    // trails by the network delay, so a window is left that much later.
                    uint64_t acked;
                    int64_t last;
                    eng->progress(0, 0.0, acked, last);
                    if (last >= 0) {
                        last_act_s = (eng_base + last) / static_cast<double>(gale::AUDIO_RATE);
                        known_act = std::max<int64_t>(known_act, static_cast<int64_t>(eng_base) + last);
                    }
                    double engine_s = (eng_base + acked) / static_cast<double>(gale::AUDIO_RATE);
                    // Back from a loss: the engine has said nothing of this visit until its
                    // ACKs pass where it came back (decide_from); quiet before that is not.
                    if (!op_here && vis_s >= dwell_v && engine_s >= dwell_v && eng_base + acked >= decide_from
                        && engine_s - last_act_s >= hold_s) break;
                    // An engine behind real time (its host loaded) must not stretch the scan
                    // of a radio: past dwell + engine_lag_cap the visit ends on the radio's
                    // time when that is quiet by the activity reported. The engine goes on to
                    // decode every sample it was sent; a call in the part it has not reached
                    // yet can be split. Not on a file read as fast as it goes (no radio to
                    // hold up), and not after a return to the engine until its ACKs pass the
                    // return point plus the lead-in (it is catching up there by design).
                    const double act_s = std::max(last_act_s, known_act >= 0 ? known_act / static_cast<double>(gale::AUDIO_RATE) : -1e9);
                    if (!op_here && src_live && eng_base + acked >= cap_from && vis_s >= dwell_v + engine_lag_cap
                        && vis_s - act_s >= hold_s)
                        break;
                } else {
                    // Hold the window while any channel shows ALE traffic: tones, a
                    // pending or printed word, or word sync. Decided on the decode thread's
                    // own timeline, as the engine's: it trails, so the window is left that
                    // much later (and a decoder slower than real time holds it to
                    // --max-hold-secs), never on activity it has not seen yet.
                    // The last activity either side reported: the engine's, up to a loss, is
                    // what a takeover's decoders have not seen yet. Decided on the decoders'
                    // own timeline, as the engine path decides on its ACKs: they trail, so a
                    // visit runs that much longer, and never ends on activity they have not
                    // seen yet (a word is worth more than scan time).
                    // Quiet at t: no activity within --hold-secs; on cat-audio (rule A, above) no word sync within
                    // --hold-secs and no detection within cat_detect_hold. The engine's activity (known_act)
                    // counts as word sync there: it does not say which it was.
                    auto secs = [](int64_t a) { return a >= 0 ? a / static_cast<double>(gale::AUDIO_RATE) : -1e9; };
                    auto quiet_at = [&](double t, double act_s, double sync_s) {
                        if (!cat_src) return t - act_s >= hold_s;
                        return t - sync_s >= hold_s && t - act_s >= cat_detect_hold;
                    };
                    auto sync_s_now = [&] { return secs(std::max<int64_t>(lset ? lset->last_sync.load() : -1, known_act)); };
                    auto decided = [&] {
                        const int64_t la = std::max<int64_t>(lset ? lset->last_act.load() : -1, known_act);
                        const double act_s = secs(la);
                        const double dec_s = lset ? lset->decoded.load() / static_cast<double>(gale::AUDIO_RATE) : vis_s;
                        return dec_s >= dwell_v && quiet_at(dec_s, act_s, sync_s_now());
                    };
                    // cat-audio at the end of its listen: wait for the decoders to finish the audio read (bounded:
                    // one block), rather than read one more block for them. Audio arriving meanwhile is the next
                    // tune's to discard, so the wait costs no audio that would be heard.
                    if (cat_src && lset && !op_here && vis_s >= dwell_v)
                        local_dec->wait_for([&] { return local_dec->idle_locked(); }, static_cast<double>(BLOCK) / plan.rate);
                    const int64_t la0 = std::max<int64_t>(lset ? lset->last_act.load() : -1, known_act);
                    if (la0 >= 0) last_act_s = la0 / static_cast<double>(gale::AUDIO_RATE);
                    const bool radio_quiet = vis_s >= dwell_v && quiet_at(vis_s, last_act_s, sync_s_now());
                    if (cat_src && vis_s >= dwell_v && !radio_quiet) cat_held = true;
                    // A WWV block due ends the visit on the radio's time (the schedule comes
                    // before scan time); the decoders finish its audio before the retune
                    // (bounded, at the block's start) and after the block, so no word in
                    // audio already read is lost.
                    if (!op_here && radio_quiet && (decided() || wwv_due())) break;  // dwell done and quiet
                }
                if (ctl) {
                    // Per block: two stores and two loads. Orders are taken only when posted.
                    ctl->visit_s.store(vis_s, std::memory_order_relaxed);
                    ctl->stream_now.store(blk.unix_first, std::memory_order_relaxed);
                    if (ctl->pending.load(std::memory_order_acquire) && take_orders(true, w, vid, remote)) break;
                    if (pub_dirty) try_publish();
                    if (op.on && op.until > 0 && blk.unix_first >= op.until) {
                        const bool was_rec = op.rec_c >= 0 && op.w == w;
                        op = HoldState{};
                        publish(op_state(), remote);
                        if (was_rec) break;  // the end of the visit closes the capture
                    }
                }
                // An operator recording runs to its own end (at most an hour), in one capture.
                if (vis_s >= max_hold_s && !(op.on && op.w == w && op.rec_c >= 0)) break;
                if (stop_at > 0 && blk.unix_first >= stop_at) break;  // schedule boundary
                if (stop_signal.load()) break;                        // a service stop: as a boundary
            }
            if (remote) eng->end(vid);
            if (!sjob.empty()) {
                gale::proto::Out e;
                e.put<uint32_t>(vid);
                spool->frame(sjob, gale::proto::END, e.b);
                spool->end(sjob);
                ++spooled_visits;
            }
            visit_eng = nullptr;
            ++visits_done;
            if (cat_held) ++cat_min_held;
            cat_prev_held = cat_held;
            if (!remote && sjob.empty()) ++local_visits;
            {
                double peak_db = 20 * std::log10(std::max(peak, 1) / 32768.0);
                bool over = src->overloads() != ovl0;
                if (rtl_src) {
                    // An 8-bit dongle on a live antenna: its own rule and gain table
                    // (gale::rtl::gain_rule). The RSP2's rule below sank it to its lowest gain.
                    int lo = 0, hi = 0;
                    rtl_src->extra_range(lo, hi);
                    gale::rtl::GainState gs{lna_extra[w], quiet_visits[w]};
                    const uint64_t rail = src->overloads() - ovl0;
                    const double rms_db = gale::rtl::rms_dbfs(rtl_sumsq, rtl_values);
                    const int step = gale::rtl::gain_rule(gs, rail, visit_samples, rms_db, lo, hi);
                    lna_extra[w] = gs.extra;
                    quiet_visits[w] = gs.quiet;
                    if (step)
                        std::fprintf(stderr, "ale-scan: window %zu: rtlsdr %s (%.0f per million at the rail, peak %.1f "
                                     "dBFS, rms %.1f dBFS): gain %.1f dB\n", w + 1, step > 0 ? "overload" : "headroom",
                                     visit_samples ? 1e6 * static_cast<double>(rail) / visit_samples : 0.0, peak_db,
                                     rms_db, rtl_src->gain_for(lna_extra[w]) / 10.0);
                } else if (!cat_src) {  // an audio receiver has no LNA here: its own AGC sets the level
                    if ((over || peak_db > -6) && lna_extra[w] < 6) {
                        ++lna_extra[w];
                        quiet_visits[w] = 0;
                        std::fprintf(stderr, "ale-scan: window %zu: %s (peak %.1f dBFS): LNA +%d\n", w + 1,
                                     over ? "ADC overload" : "little headroom", peak_db, lna_extra[w]);
                    } else if (!over && peak_db < -30 && lna_extra[w] > 0 && ++quiet_visits[w] >= 15) {
                        --lna_extra[w];
                        quiet_visits[w] = 0;
                        std::fprintf(stderr, "ale-scan: window %zu: headroom back (peak %.1f dBFS): LNA +%d\n", w + 1,
                                     peak_db, lna_extra[w]);
                    } else if (peak_db >= -30) {
                        quiet_visits[w] = 0;
                    }
                }
                if (gap) ++gap_visits;
                if ((engine && engine->up()) || (overflow && overflow->up())) {
                    std::string lna = "[";
                    for (size_t i = 0; i < lna_extra.size(); ++i) lna += (i ? "," : "") + std::to_string(lna_extra[i]);
                    lna += "]";
                    char js[1024];
                    std::snprintf(js, sizeof js,
                                  "{\"t\":%.3f,\"window\":%zu,\"visit_s\":%.2f,\"peak_dbfs\":%.1f,\"overload\":%s,"
                                  "\"overloads_total\":%u,\"lna_extra\":%s,\"gap\":%s,\"gap_visits\":%llu,"
                                  "\"visits\":%llu,\"local_visits\":%llu,\"clock\":\"%s\",\"clock_age_s\":%.0f,"
                                  "\"wwv_blocks\":%ld,\"route\":\"%s\",\"station_backlog_s\":%.1f,"
                                  "\"spooled_visits\":%llu,\"spool_jobs\":%zu}",
                                  now_unix(), w + 1, visit_samples / plan.rate, peak_db, over ? "true" : "false",
                                  src->overloads(), lna.c_str(), gap ? "true" : "false",
                                  static_cast<unsigned long long>(gap_visits),
                                  static_cast<unsigned long long>(visits_done),
                                  static_cast<unsigned long long>(local_visits), clk.valid ? "wwv" : "host",
                                  clk.valid ? now_unix() - clk.t_unix : -1.0, wwv_blocks, route.on() ? "overflow" : "station",
                                  engine && engine->up() ? engine->lag_s() : 0.0,
                                  static_cast<unsigned long long>(spooled_visits.load()), drainer ? drainer->waiting() : size_t(0));
                    if (engine && engine->up()) engine->status(js);
                    if (overflow && overflow->up()) overflow->status(js);
                }
            }
            if (lset) local_dec->post_finish(lset);
            lset.reset();
            if (lost_audio_total)
                std::fprintf(stderr, "ale-scan: visit %u: %.3f s of audio lost (radio losses, and samples skipped by a reader behind the radio)\n",
                             vid, lost_audio_total / static_cast<double>(gale::AUDIO_RATE));
            if (ctl) publish(op_state(), false);
            if (verbose)
                std::fprintf(stderr, "ale-scan: window %zu (%.3f MHz) %.2f s%s, %s, peak %.1f dBFS\n", w + 1,
                             win.center_hz / 1e6, visit_samples / plan.rate,
                             op.on && op.w == w ? " (operator hold)" : visit_samples / plan.rate > dwell_v + 0.05 ? " (held)" : "", remote || !sjob.empty() ? "engine" : "local",
                             20 * std::log10(std::max(peak, 1) / 32768.0));
            if (ctl && op.on) break;  // a held visit is a cycle: a due WWV block, the reconnect, --cycles
        }
    }
    if (cat_src)
        std::fprintf(stderr, "ale-scan: cat-audio: %llu short visits of %llu (under one word of audio after CAT and "
                     "settle)\n", cat_short, cat_visits);
    if (ctl) {
        // Scanning is over, so this publish may wait, at most 2 s: status must not keep the
        // last visit's state for good.
        publish("stopping", false);
        if (!gale::ctl::retry_within(2.0, [&] { if (pub_dirty) try_publish(); return !pub_dirty; }))
            std::fprintf(stderr, "ale-scan: control: could not publish \"stopping\" within 2 s\n");
    }
    // Let the engine finish the last visit and send its last words before exiting. It can
    // trail far behind a replay faster than real time, or a loaded engine host behind the
    // radio, so wait for as long as it keeps acknowledging audio; give up when it has gone
    // 60 s without, or, on a stop signal, STOP_DRAIN_S in all (systemd kills at its stop
    // timeout), and then decode here what it had not finished.
    // Each engine (the station's and the overflow engine) is waited for at the same time.
    // What one has not finished is spooled (with --spool) for the next run, or decoded here.
    // A slot boundary: the overflow engine gets no longer than the station's engine (and 5 s);
    // what it has not finished then is spooled for the next slot's run.
    const bool at_slot_end = stop_at > 0 && stream_now >= stop_at;
    std::atomic<bool> give_up_overflow{false};
    auto finish_engine = [&](Engine* e) {
        if (!e || !e->up() || e->last_visit() == 0) return;  // 0: no visit was sent
        const bool by_signal = stop_signal.load();
        if (by_signal)
            std::fprintf(stderr, "ale-scan: stop signal: visit ended; waiting for engine %s to finish it (at most %.0f s)\n",
                         e->addr().c_str(), STOP_DRAIN_S);
        uint64_t acked = 0, seen = 0;
        int64_t last;
        const auto began = std::chrono::steady_clock::now();
        auto moved = began;
        for (;;) {
            e->progress(UINT64_MAX, 1.0, acked, last);
            if (acked == UINT64_MAX || !e->up()) break;
            const auto now = std::chrono::steady_clock::now();
            if (acked != seen) {
                seen = acked;
                moved = now;
            }
            const bool stalled = now - moved > std::chrono::seconds(60);
            const bool too_long = (by_signal && now - began > std::chrono::duration<double>(STOP_DRAIN_S))
                                  || (e == overflow.get() && give_up_overflow.load());
            if (stalled || too_long) {
                std::fprintf(stderr, "ale-scan: engine %s: %s at end of input (%.1f s of the last visit acknowledged); "
                                     "%s the rest\n",
                             e->addr().c_str(), stalled ? "no progress for 60 s" : "not finished within the stop wait",
                             acked / static_cast<double>(gale::AUDIO_RATE), spool ? "spooling" : "decoding here");
                engine_lost(e, 0, nullptr, nullptr, nullptr, nullptr);
                break;
            }
        }
        if (acked == UINT64_MAX && e->up()) {
            std::fprintf(stderr, "ale-scan: engine finished visit %u: %llu audio samples per channel sent, after %.1f s\n",
                         e->last_visit(), static_cast<unsigned long long>(e->sent()),
                         std::chrono::duration<double>(std::chrono::steady_clock::now() - began).count());
        }
    };
    {
        std::atomic<bool> o_done{false};
        std::thread ot([&] {
            finish_engine(overflow.get());
            o_done = true;
        });
        finish_engine(engine.get());
        if (at_slot_end) {
            const auto until = std::chrono::steady_clock::now() + std::chrono::seconds(5);
            while (!o_done.load() && std::chrono::steady_clock::now() < until)
                std::this_thread::sleep_for(std::chrono::milliseconds(50));
            give_up_overflow = true;
        }
        ot.join();
    }
    if (engine && engine->lost()) engine_lost(engine.get(), 0, nullptr, nullptr, nullptr, nullptr);
    if (overflow && overflow->lost()) engine_lost(overflow.get(), 0, nullptr, nullptr, nullptr, nullptr);
    // At the end of input (not on a stop: the next run takes over what is left), the spool
    // drains, verdicts handed over come back and results stop arriving, while an engine can
    // take them: at most END_WAIT_S. What is left stays on disk (the spool) or on the
    // overflow engine (results), for the next run.
    // At a slot boundary (--stop-at) nothing waits on overflow work either: the next slot's
    // run starts at once and takes over the spool, the verdicts handed over and the results.
    if (!stop_signal.load() && !at_slot_end && (drainer || shipper || (results && overflow))) {
        constexpr double END_WAIT_S = 600;
        const double t0 = gale::route::mono_s();
        if (spool) spool->flush(30);
        for (;;) {
            check_lost(0);
            if (engine) engine->poll();
            if (overflow) overflow->poll();
            route_tick();
            if (shipper) shipper->wake();
            const bool drained = !drainer || (drainer->waiting() == 0 && !drainer->busy());
            const bool verdicts = !shipper || shipper->pending() == 0;
            const bool quiet = !results || !overflow || !overflow->up()
                               || gale::route::mono_s() - std::max(results->last_frame(), t0) > 10;
            const bool stuck = drain_to.load() == 0 && !drained && gale::route::mono_s() - t0 > 30;
            if ((drained && verdicts && quiet) || stuck || gale::route::mono_s() - t0 > END_WAIT_S) {
                if (!drained || !verdicts)
                    std::fprintf(stderr, "ale-scan: end of input: %zu spool job(s) and %zu verdict(s) handed over left for "
                                         "the next run\n", drainer ? drainer->waiting() : size_t(0),
                                 shipper ? shipper->pending() : size_t(0));
                break;
            }
            std::this_thread::sleep_for(std::chrono::milliseconds(250));
        }
    }
    // Every visit finished (END acknowledged): each side closes with nothing unread.
    if (engine && engine->up()) engine->finish(5.0);
    if (overflow && overflow->up()) overflow->finish(5.0);
    // A hung store must not hold the exit: each part gets 10 s to stop, and one that does
    // not is left to the process's end (leaked, with one line).
    auto stop_part = [](auto& p, const char* what) {
        if (!p) return;
        p->request_stop();
        if (p->stopped_within(10)) {
            p.reset();
        } else {
            std::fprintf(stderr, "ale-scan: %s did not stop within 10 s (a hung store?); left to the exit\n", what);
            (void)p.release();
        }
    };
    stop_part(shipper, "the verdict shipper");
    stop_part(drainer, "the spool drainer");
    if (spool && !spool->flush(30)) std::fprintf(stderr, "ale-scan: spool: not all written within 30 s of the end\n");
    stop_part(spool, "the spool writer");
    if (rtl_src)
        std::fprintf(stderr, "ale-scan: rtlsdr: %u samples at the rail, %u timeline breaks, %s at the end\n",
                     rtl_src->overloads(), rtl_src->breaks(), rtl_src->gain_status().c_str());
    src->close();
    local_dec->drain();  // every word decoded here is out before the exit
    local_dec->stop();
    return cat_audio_lost.empty() ? 0 : 1;  // cat-audio: the audio stopped (issue #177)
}
