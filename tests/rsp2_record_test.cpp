// SPDX-License-Identifier: GPL-3.0-or-later
//
// rsp2_record's arguments, refusals and sidecar (src/rsp2_record.h), off-air.
//
//   rsp2_record_test [SCRATCH_DIR]
//
// SCRATCH_DIR: an existing directory allowed by the recorder. CTest uses its working
// directory when allowed, or the test user's home. A fake /proc and store are created there.
// The per-model tables (src/sdr_model.h) are tested here, including the RSP2 arguments that
// predate the RSPdx. The SDRplay device path in src/rsp2_record.cpp requires a receiver.

#include "rsp2_record.h"

#include <cstdio>
#include <cstdlib>
#include <filesystem>
#include <fstream>
#include <string>
#include <sys/stat.h>
#include <vector>

using namespace gale::rec;

static int fails = 0, checks = 0;
#define CHECK(c)                                                         \
    do {                                                                 \
        ++checks;                                                        \
        if (!(c)) {                                                      \
            ++fails;                                                     \
            std::fprintf(stderr, "FAIL %s:%d: %s\n", __FILE__, __LINE__, #c); \
        }                                                                \
    } while (0)

static bool parse(std::vector<const char*> v, Args& a, std::string& err) {
    v.insert(v.begin(), "rsp2-record");
    a = Args();
    err.clear();
    return parse_args(static_cast<int>(v.size()), v.data(), a, err);
}

// parse_args, then the model's input and LNA (resolve_model), as rsp2-record does once the API names it.
static bool parse_on(gale::sdr::Model m, std::vector<const char*> v, Args& a, std::string& err) {
    return parse(std::move(v), a, err) && resolve_model(a, m, err);
}
static bool parse_rsp2(std::vector<const char*> v, Args& a, std::string& err) {
    return parse_on(gale::sdr::Model::Rsp2, std::move(v), a, err);
}

static void write_file(const std::string& p, const std::string& s) {
    std::ofstream f(p, std::ios::binary);
    f << s;
}

static void fake_proc(const std::string& root, const std::string& pid, const std::string& cmdline, const std::string& comm) {
    mkdir(root.c_str(), 0700);
    const std::string d = root + "/" + pid;
    mkdir(d.c_str(), 0700);
    write_file(d + "/cmdline", cmdline);
    write_file(d + "/comm", comm + "\n");
}

static bool has(const std::string& s, const std::string& sub) { return s.find(sub) != std::string::npos; }

static void test_args() {
    Args a;
    std::string err;
    // Good: defaults filled in.
    CHECK(parse_rsp2({"--out-dir", "x", "--dial-hz", "7100000", "--seconds", "30"}, a, err));
    CHECK(a.offset_hz == 10000 && a.rate == 2e6 && a.bw_khz == 200 && a.lna == 4 && a.if_gr_db == 59 &&
          a.antenna == 'H' && a.name == "capture" && a.seconds == 30);
    // The LNA default follows the port: most attenuation.
    CHECK(parse_rsp2({"--out-dir", "x", "--dial-hz", "7100000", "--seconds", "1", "--antenna", "A"}, a, err) && a.lna == 8);
    CHECK(parse_rsp2({"--out-dir", "x", "--dial-hz", "7100000", "--seconds", "1", "--offset-hz", "-12000", "--lna", "2",
                      "--ifgr", "40", "--name", "lead_1"},
                     a, err));
    CHECK(a.offset_hz == -12000 && a.lna == 2 && a.if_gr_db == 40 && a.name == "lead_1");
    CHECK(parse({"--help"}, a, err) && a.help);

    // Required values.
    CHECK(!parse({"--dial-hz", "7100000", "--seconds", "1"}, a, err) && has(err, "--out-dir"));
    CHECK(!parse({"--out-dir", "x", "--seconds", "1"}, a, err) && has(err, "--dial-hz"));
    CHECK(!parse({"--out-dir", "x", "--dial-hz", "7100000"}, a, err) && has(err, "--seconds"));
    CHECK(!parse({"--out-dir", "x", "--dial-hz"}, a, err) && has(err, "needs a value"));
    CHECK(!parse({"--bogus", "1"}, a, err) && has(err, "unknown option"));
    CHECK(!parse({"stray"}, a, err) && has(err, "unexpected"));

    // Bad values; the dial is never echoed.
    CHECK(!parse({"--out-dir", "x", "--dial-hz", "71x", "--seconds", "1"}, a, err) && !has(err, "71x"));
    CHECK(!parse({"--out-dir", "x", "--dial-hz", "5", "--seconds", "1"}, a, err));
    CHECK(!parse({"--out-dir", "x", "--dial-hz", "7100000", "--seconds", "0"}, a, err));
    CHECK(!parse({"--out-dir", "x", "--dial-hz", "7100000", "--seconds", "601"}, a, err));
    CHECK(!parse({"--out-dir", "x", "--dial-hz", "7100000", "--seconds", "nan"}, a, err));
    CHECK(!parse({"--out-dir", "x", "--dial-hz", "7100000", "--seconds", "1", "--rate", "1e6"}, a, err));
    CHECK(!parse({"--out-dir", "x", "--dial-hz", "7100000", "--seconds", "1", "--bw-khz", "250"}, a, err));
    CHECK(!parse_rsp2({"--out-dir", "x", "--dial-hz", "7100000", "--seconds", "1", "--lna", "5"}, a, err) && has(err, "--lna"));
    CHECK(!parse({"--out-dir", "x", "--dial-hz", "7100000", "--seconds", "1", "--lna", "2.5"}, a, err));
    CHECK(!parse({"--out-dir", "x", "--dial-hz", "7100000", "--seconds", "1", "--ifgr", "60"}, a, err));
    CHECK(!parse_rsp2({"--out-dir", "x", "--dial-hz", "7100000", "--seconds", "1", "--antenna", "C"}, a, err) &&
          has(err, "not an input of the RSP2"));
    CHECK(!parse({"--out-dir", "x", "--dial-hz", "7100000", "--seconds", "1", "--antenna", "D"}, a, err));
    CHECK(!parse({"--out-dir", "x", "--dial-hz", "7100000", "--seconds", "1", "--antenna", "AB"}, a, err));
    CHECK(!parse({"--out-dir", "x", "--dial-hz", "7100000", "--seconds", "1", "--name", "../up"}, a, err));
    CHECK(!parse({"--out-dir", "x", "--dial-hz", "7100000", "--seconds", "1", "--name", ".hidden"}, a, err));
    CHECK(!parse({"--out-dir", "x", "--dial-hz", "7100000", "--seconds", "1", "--bw-khz", "5000", "--rate", "2e6"}, a, err));

    // DC clear of dial+-300..3000 Hz and the carrier: |offset| >= 5000.
    CHECK(!parse({"--out-dir", "x", "--dial-hz", "7100000", "--seconds", "1", "--offset-hz", "0"}, a, err) && has(err, "DC"));
    CHECK(!parse({"--out-dir", "x", "--dial-hz", "7100000", "--seconds", "1", "--offset-hz", "1500"}, a, err));
    CHECK(!parse({"--out-dir", "x", "--dial-hz", "7100000", "--seconds", "1", "--offset-hz", "-4999"}, a, err));
    CHECK(parse({"--out-dir", "x", "--dial-hz", "7100000", "--seconds", "1", "--offset-hz", "-5000"}, a, err));
    // And inside the IF filter: 200 kHz holds up to 80 kHz - 3 kHz.
    CHECK(parse({"--out-dir", "x", "--dial-hz", "7100000", "--seconds", "1", "--offset-hz", "77000"}, a, err));
    CHECK(!parse({"--out-dir", "x", "--dial-hz", "7100000", "--seconds", "1", "--offset-hz", "77001"}, a, err));

    std::string e2;
    CHECK(offset_clear(5000, 2e6, 200, e2) && offset_clear(-5000, 2e6, 200, e2));
    CHECK(!offset_clear(4000, 2e6, 200, e2) && !offset_clear(200, 2e6, 200, e2));
}

// The rule parse_args applied to the RSP2 before the RSPdx, kept here as the reference.
static bool old_rsp2_rule(Args& a, std::string& err) {
    if (!a.antenna) a.antenna = 'H';
    if (a.antenna != 'H' && a.antenna != 'A' && a.antenna != 'B') { err = "bad value for --antenna"; return false; }
    const int lna_max = a.antenna == 'H' ? 4 : 8;
    if (a.lna < 0) a.lna = lna_max;
    if (a.lna > lna_max) { err = "--lna above " + std::to_string(lna_max) + " on antenna " + a.antenna; return false; }
    return true;
}

static void test_models() {
    using gale::sdr::Model;
    namespace sdr = gale::sdr;
    // hwVer, sdrplay_api.h 3.15; anything else is no receiver of ours.
    CHECK(sdr::model_of_hw(2) == Model::Rsp2 && sdr::model_of_hw(4) == Model::RspDx && sdr::model_of_hw(7) == Model::RspDxR2);
    CHECK(sdr::model_of_hw(1) == Model::None && sdr::model_of_hw(3) == Model::None && sdr::model_of_hw(6) == Model::None &&
          sdr::model_of_hw(255) == Model::None);
    CHECK(std::string(sdr::antennas(Model::Rsp2)) == "HAB" && std::string(sdr::antennas(Model::RspDx)) == "ABC" &&
          std::string(sdr::antennas(Model::RspDxR2)) == "ABC");
    CHECK(sdr::default_antenna(Model::Rsp2) == 'H' && sdr::default_antenna(Model::RspDx) == 'A');
    CHECK(!sdr::antenna_ok(Model::RspDx, 'H') && !sdr::antenna_ok(Model::Rsp2, 'C') && !sdr::antenna_ok(Model::Rsp2, 0));
    CHECK(std::string(sdr::model_word(Model::Rsp2)) == "rsp2");  // name() and the log lines: "rsp2 SERIAL"

    // RSP2: the states it always had, at every frequency (Hi-Z 0..4, A/B 0..8).
    for (double f : {1.8e6, 7.1e6, 9e6, 14e6, 18e6, 29.7e6, 60e6, 420e6})
        CHECK(sdr::lna_max(Model::Rsp2, 'H', f) == 4 && sdr::lna_max(Model::Rsp2, 'A', f) == 8 &&
              sdr::lna_max(Model::Rsp2, 'B', f) == 8);
    // ale-scan's RSP2 defaults (Rsp2Options -1: the model's): 2 between, 1 high, 4 low, as before.
    CHECK(sdr::lna_defaults(Model::Rsp2).mid == 2 && sdr::lna_defaults(Model::Rsp2).high == 1 &&
          sdr::lna_defaults(Model::Rsp2).low == 4);

    // RSPdx and RSPdxR2: the API guide's LNA states by frequency (section 5), the smaller at an edge.
    for (Model m : {Model::RspDx, Model::RspDxR2}) {
        CHECK(sdr::lna_max(m, 'A', 1.8e6) == 18 && sdr::lna_max(m, 'B', 7.1e6) == 18 && sdr::lna_max(m, 'C', 11.99e6) == 18);
        CHECK(sdr::lna_max(m, 'A', 12e6) == 18 && sdr::lna_max(m, 'A', 12.01e6) == 19 && sdr::lna_max(m, 'A', 29.7e6) == 19);
        CHECK(sdr::lna_max(m, 'A', 50e6) == 19 && sdr::lna_max(m, 'A', 55e6) == 24 && sdr::lna_max(m, 'A', 144e6) == 26);
        CHECK(sdr::lna_max(m, 'A', 300e6) == 27 && sdr::lna_max(m, 'A', 430e6) == 20 && sdr::lna_max(m, 'A', 1296e6) == 18);
        const sdr::LnaDefaults d = sdr::lna_defaults(m);
        CHECK(d.mid == 4 && d.high == 2 && d.low == 10 && d.low <= sdr::lna_max(m, 'A', 1.8e6));
        // ale-scan's RSPdx defaults: on every HF frequency of their band, the state nearest the RSP2's
        // Hi-Z gain reduction for that band (low 37 dB, mid 12 dB, high 6 dB).
        const sdr::LnaDefaults r = sdr::lna_defaults(Model::Rsp2);
        for (double f : {1.8e6, 3.5e6, 5.3e6, 7.1e6, 8.99e6})
            CHECK(sdr::rspdx_state_nearest(f, sdr::lna_gr_db(Model::Rsp2, 'H', f, r.low)) == d.low);
        for (double f : {9e6, 10.1e6, 12e6, 14e6, 17.99e6})
            CHECK(sdr::rspdx_state_nearest(f, sdr::lna_gr_db(Model::Rsp2, 'H', f, r.mid)) == d.mid);
        for (double f : {18e6, 21e6, 24.9e6, 28e6, 29.7e6, 50e6, 55e6})
            CHECK(sdr::rspdx_state_nearest(f, sdr::lna_gr_db(Model::Rsp2, 'H', f, r.high)) == d.high);
    }

    // The tables (API guide 3.15 section 5): each row as long as the API's count, rising in the RSPdx's.
    {
        int n = 0;
        const sdr::GrRow* dx = sdr::rspdx_gr(n);
        const int counts[] = {19, 20, 25, 27, 28, 21, 19};
        CHECK(n == 7);
        for (int i = 0; i < n; ++i) {
            CHECK(dx[i].n == counts[i] && dx[i].gr[0] == 0);
            for (int k = 1; k < dx[i].n; ++k) CHECK(dx[i].gr[k] > dx[i].gr[k - 1]);
            for (int k = dx[i].n; k < 28; ++k) CHECK(dx[i].gr[k] == 0);
        }
        CHECK(dx[0].gr[18] == 60 && dx[1].gr[19] == 60 && dx[2].gr[24] == 80 && dx[3].gr[26] == 84 &&
              dx[4].gr[27] == 84 && dx[5].gr[20] == 67 && dx[6].gr[18] == 65);
        CHECK(sdr::rsp2_hiz_gr().n == 5 && sdr::rsp2_hiz_gr().gr[4] == 37);
        const sdr::GrRow* ab = sdr::rsp2_ab_gr(n);
        CHECK(n == 3 && ab[0].n == 9 && ab[0].gr[8] == 64 && ab[1].gr[5] == 41 && ab[2].gr[5] == 34);
    }

    // rsp2-record's fixed state, per RSPdx row: the RSP2's reference dB there, the RSPdx state and its dB.
    //   0-12 MHz     37 -> 10 (36)     12-50 MHz   37 -> 11 (36)     50-60 MHz   37 -> 11 (38)
    //   60-250 MHz   64 -> 19 (63)     250-420 MHz 64 -> 20 (63)     420-1000    41 -> 11 (40)
    //   1000-2000    34 -> 8 (35)
    struct Map { double f; int ref, state, gr; };
    const Map maps[] = {{1.8e6, 37, 10, 36}, {7.1e6, 37, 10, 36}, {11.99e6, 37, 10, 36}, {12e6, 37, 10, 36},
                        {12.01e6, 37, 11, 36}, {14.1e6, 37, 11, 36}, {29.7e6, 37, 11, 36}, {50e6, 37, 11, 36},
                        {55e6, 37, 11, 38}, {60e6, 37, 11, 38}, {144e6, 64, 19, 63}, {300e6, 64, 20, 63},
                        {430e6, 41, 11, 40}, {1296e6, 34, 8, 35}};
    for (const Map& x : maps)
        for (Model m : {Model::RspDx, Model::RspDxR2})
            for (char an : {'A', 'B', 'C'}) {
                CHECK(sdr::rsp2_record_ref_gr_db(x.f) == x.ref);
                CHECK(sdr::fixed_lna(m, an, x.f) == x.state);
                CHECK(sdr::lna_gr_db(m, an, x.f, x.state) == x.gr);
                CHECK(x.state <= sdr::lna_max(m, an, x.f));
            }
    // The RSP2's fixed state is its most attenuation, as before, on every input and frequency.
    for (double f : {1.8e6, 7.1e6, 14.1e6, 29.7e6, 60e6, 144e6, 430e6, 1296e6})
        for (char an : {'H', 'A', 'B'})
            CHECK(sdr::fixed_lna(Model::Rsp2, an, f) == sdr::lna_max(Model::Rsp2, an, f));
    CHECK(sdr::lna_gr_db(Model::Rsp2, 'H', 7.1e6, 4) == 37 && sdr::lna_gr_db(Model::Rsp2, 'A', 7.1e6, 8) == 64);

    // rsp2-record on an RSP2: every input and LNA left open or given, byte for byte the old rule.
    const char* ants[] = {nullptr, "H", "A", "B", "C"};
    const char* lnas[] = {nullptr, "0", "2", "4", "5", "8", "9", "18"};
    for (const char* an : ants)
        for (const char* ln : lnas) {
            std::vector<const char*> v = {"--out-dir", "x", "--dial-hz", "7100000", "--seconds", "1"};
            if (an) { v.push_back("--antenna"); v.push_back(an); }
            if (ln) { v.push_back("--lna"); v.push_back(ln); }
            Args now, old;
            std::string e_now, e_old;
            const bool ok_now = parse_rsp2(v, now, e_now);
            const bool parsed = parse(v, old, e_old);
            const bool ok_old = parsed && old_rsp2_rule(old, e_old);
            CHECK(ok_now == ok_old);
            if (ok_now && ok_old) CHECK(now.antenna == old.antenna && now.lna == old.lna);
            if (!ok_now && !ok_old && ln && an && std::string(an) != "C") CHECK(e_now == e_old);
        }

    // rsp2-record on an RSPdx: A by default, the RSP2's gain reduction at the tuner, H refused.
    Args a;
    std::string err;
    CHECK(parse_on(Model::RspDx, {"--out-dir", "x", "--dial-hz", "7100000", "--seconds", "1"}, a, err) &&
          a.antenna == 'A' && a.lna == 10);
    CHECK(parse_on(Model::RspDxR2, {"--out-dir", "x", "--dial-hz", "14100000", "--seconds", "1", "--antenna", "C"}, a, err) &&
          a.antenna == 'C' && a.lna == 11);
    CHECK(parse_on(Model::RspDx, {"--out-dir", "x", "--dial-hz", "7100000", "--seconds", "1", "--lna", "12"}, a, err) &&
          a.lna == 12);
    CHECK(!parse_on(Model::RspDx, {"--out-dir", "x", "--dial-hz", "7100000", "--seconds", "1", "--lna", "19"}, a, err) &&
          has(err, "--lna above 18"));
    CHECK(!parse_on(Model::RspDx, {"--out-dir", "x", "--dial-hz", "7100000", "--seconds", "1", "--antenna", "H"}, a, err) &&
          has(err, "not an input of the RSPdx (ABC)"));
    CHECK(!parse_on(Model::None, {"--out-dir", "x", "--dial-hz", "7100000", "--seconds", "1"}, a, err) && has(err, "no RSP2 found"));
}

static void test_scratch(const std::string& work) {
    std::string real, err;
    const std::string job = work + "/job";
    const std::string store = work + "/store";
    mkdir(job.c_str(), 0700);
    mkdir(store.c_str(), 0700);
    mkdir((store + "/eng").c_str(), 0700);
    CHECK(symlink(store.c_str(), (work + "/store_link").c_str()) == 0);
    const std::vector<std::string> forb = {"/tmp", "/var/tmp", "/dev/shm", store};
    CHECK(scratch_dir_ok(job, forb, real, err));
    CHECK(real.back() != '/' && has(real, "/job"));
    CHECK(!scratch_dir_ok("/tmp", forb, real, err) && has(err, "/tmp"));
    CHECK(!scratch_dir_ok("/dev/shm", forb, real, err));
    CHECK(!scratch_dir_ok("/var/tmp", forb, real, err));
    CHECK(!scratch_dir_ok(store + "/eng", forb, real, err) && has(err, "never there"));
    CHECK(!scratch_dir_ok(work + "/store_link", forb, real, err));  // through a symlink
    CHECK(!scratch_dir_ok(work + "/missing", forb, real, err));
    write_file(work + "/a_file", "x");
    CHECK(!scratch_dir_ok(work + "/a_file", forb, real, err) && has(err, "not a directory"));
    // The real roots are in the list.
    const auto roots = forbidden_roots();
    bool t = false, s = false;
    for (const auto& r : roots) { t = t || r == "/tmp"; s = s || r == "/srv/greybeard-store"; }
    CHECK(t && s && roots.size() == 4);
    CHECK(under("/tmp", "/tmp") && under("/tmp/a", "/tmp/") && !under("/tmpx", "/tmp") && !under("/a", ""));
}

static void test_proc(const std::string& work) {
    const std::string p = work + "/proc";
    fake_proc(p, "100", std::string("bash\0-c\0ls\0", 11), "bash");
    fake_proc(p, "self", std::string("x\0", 2), "x");  // not a pid
    CHECK(ale_scan_holding(p) == 0);
    fake_proc(p, "200", std::string("/opt/gale/ale-scan\0--replay\0f.cs16\0", 35), "ale-scan");
    CHECK(ale_scan_holding(p) == 0);  // a replay holds no radio
    fake_proc(p, "201", std::string("python3\0ale-scan-wrapper\0", 25), "python3");
    CHECK(ale_scan_holding(p) == 0);
    fake_proc(p, "300", std::string("/usr/local/bin/ale-scan\0--plan\0p.txt\0", 37), "ale-scan");
    CHECK(ale_scan_holding(p) == 300);
    // No command line to read (another user's process): its name alone counts.
    const std::string p2 = work + "/proc2";
    fake_proc(p2, "400", "", "ale-scan");
    CHECK(ale_scan_holding(p2) == 400);
    CHECK(ale_scan_holding(p2, "rtlsdr") == 400);  // either radio
    CHECK(ale_scan_holding(work + "/no-such-proc") == 0);
    // An ale-scan on the RTL-SDR holds the RTL-SDR, not the RSP2; no --source is the RSP2.
    const std::string p3 = work + "/proc3";
    fake_proc(p3, "500", std::string("ale-scan\0--source\0rtlsdr\0--plan\0p\0", 33), "ale-scan");
    CHECK(ale_scan_holding(p3) == 0);
    CHECK(ale_scan_holding(p3, "rtlsdr") == 500);
    CHECK(ale_scan_holding(p, "rtlsdr") == 0);  // pid 300 has no --source: the RSP2
    fake_proc(p3, "501", std::string("ale-scan\0--source\0rsp2\0--plan\0p\0", 31), "ale-scan");
    CHECK(ale_scan_holding(p3) == 501);
}

static void test_sidecar(const std::string& work) {
    CHECK(iso_utc(0) == "");
    CHECK(iso_utc(1764892800.25) == "2025-12-05T00:00:00.250000Z");
    CHECK(iso_utc(1764892800.9999996) == "2025-12-05T00:00:01.000000Z");
    CHECK(json_str("a\"b\\c\n") == "\"a\\\"b\\\\c\\u000a\"");

    Meta m;
    m.start_unix = 1764892800.5;
    m.rate = 2e6;
    m.offset_hz = -10000;
    m.bw_khz = 200;
    m.lna = 4;
    m.if_gr_db = 59;
    m.antenna = 'H';
    m.samples = 3000000;
    m.requested_s = 2;
    m.lost = 1344;
    m.unsized_gaps = 1;
    m.overloads = 2;
    m.complete = false;
    m.reason = "stopped by signal";
    const std::string s = sidecar_json(m);
    CHECK(has(s, "\"start_utc\": \"2025-12-05T00:00:00.500000Z\""));
    CHECK(has(s, "\"start_unix\": 1764892800.5,"));
    CHECK(has(s, "\"rate\": 2000000,"));
    CHECK(has(s, "\"centre_offset_hz\": -10000,"));
    CHECK(has(s, "\"gain\": {\"lna_state\": 4, \"if_gr_db\": 59, \"antenna\": \"H\", \"agc\": false}"));
    CHECK(has(s, "\"samples\": 3000000,"));
    CHECK(has(s, "\"seconds\": 1.5,"));
    CHECK(has(s, "\"requested_seconds\": 2,"));
    CHECK(has(s, "\"lost_samples\": 1344,"));
    CHECK(has(s, "\"unsized_gaps\": 1,"));
    CHECK(has(s, "\"overloads\": 2,"));
    CHECK(has(s, "\"complete\": false,"));
    CHECK(has(s, "\"reason\": \"stopped by signal\""));
    // Offsets only: no absolute frequency key.
    CHECK(!has(s, "center_hz") && !has(s, "tuner_hz") && !has(s, "dial"));
    // Balanced and parseable by eye: one object.
    CHECK(s.front() == '{' && s.substr(s.size() - 2) == "}\n");

    const std::string path = work + "/side.json";
    std::string err;
    m.complete = true;
    m.reason.clear();
    CHECK(write_sidecar(path, m, err));
    std::ifstream f(path);
    std::string back((std::istreambuf_iterator<char>(f)), std::istreambuf_iterator<char>());
    CHECK(back == sidecar_json(m) && has(back, "\"complete\": true"));
    struct stat st;
    CHECK(stat((path + ".part").c_str(), &st) != 0);  // renamed into place
    CHECK(!write_sidecar(work + "/no-such-dir/side.json", m, err));
}

int main(int argc, char** argv) {
    if (argc > 2) {
        std::fprintf(stderr, "usage: rsp2_record_test [SCRATCH_DIR]\n");
        return 2;
    }
    std::string real, err;
    const auto allowed = [&](const char* path) {
        return path && *path && scratch_dir_ok(path, forbidden_roots(), real, err);
    };
    const bool ready = argc == 2 ? allowed(argv[1]) : allowed(".") || allowed(std::getenv("HOME"));
    if (!ready) {
        std::fprintf(stderr, "rsp2_record_test: %s\n", err.empty() ? "no scratch directory provided" : err.c_str());
        return 2;
    }
    std::string tmpl = real + "/rsp2_record_test.XXXXXX";  // fresh each run
    if (!mkdtemp(&tmpl[0])) {
        std::fprintf(stderr, "rsp2_record_test: cannot make a directory in %s\n", real.c_str());
        return 2;
    }
    const std::string work = tmpl;
    test_args();
    test_models();
    test_scratch(work);
    test_proc(work);
    test_sidecar(work);
    std::error_code cleanup_error;
    std::filesystem::remove_all(work, cleanup_error);
    CHECK(!cleanup_error);
    std::printf("rsp2_record_test: %d of %d checks passed\n", checks - fails, checks);
    return fails ? 1 : 0;
}
