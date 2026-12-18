// SPDX-License-Identifier: GPL-3.0-or-later
//
// Unit tests of src/decode_route.h: hysteresis, the word ledger, the spool (failover to
// its fallback mid-job, a crash's .part adopted, each frame read once), FILE frames and
// the station's FileSink (size and sha256 checked, a bad file asked for again, a repeat
// kept once), and sha256 against known digests.
//
//   decode_route_unit DIR      (DIR: an empty scratch directory)
//
// Prints one line per check and "decode_route_unit: PASS (N checks)"; exit 0 when all pass.

#include "data_capture.h"
#include "decode_route.h"

#include <cstdio>
#include <string>
#include <sys/stat.h>
#include <sys/socket.h>

using namespace gale;
using namespace gale::route;

static int checks = 0, fails = 0;
static void check(bool ok, const std::string& what) {
    ++checks;
    if (!ok) ++fails;
    std::printf("%s %s\n", ok ? "ok  " : "FAIL", what.c_str());
}

static std::vector<uint8_t> audio_payload(uint32_t id, uint32_t n, int16_t v) {
    proto::Out o;
    o.put<uint32_t>(id);
    o.put<uint32_t>(n);
    o.put<uint8_t>(0);
    for (uint32_t i = 0; i < n; ++i) o.put<int16_t>(v);
    return o.b;
}


// A stand-in engine for the drainer: answers the probe, then per visit id behaves as told.
//   'n' normal: ACK each AUDIO, END with all ones; 's' stall: ACK 3 AUDIO frames, then none,
//   holding the link; 'd' drop: close right after the probe; 'r' refuse: ACK_REFUSED on VISIT.
struct FakeEngine {
    int ls = -1, port = 0;
    std::function<char(uint32_t)> mode;  // by visit id; id 0: before any VISIT ('d' drops there)
    std::atomic<int> connects{0};
    std::atomic<bool> stop{false};
    std::thread th;
    explicit FakeEngine(std::function<char(uint32_t)> m) : mode(std::move(m)) {
        std::string err;
        ls = proto::listen_tcp("127.0.0.1:0", err);
        sockaddr_in a{};
        socklen_t al = sizeof a;
        getsockname(ls, reinterpret_cast<sockaddr*>(&a), &al);
        port = ntohs(a.sin_port);
        ::listen(ls, 8);
        th = std::thread([this] { run(); });
    }
    ~FakeEngine() {
        stop = true;
        ::shutdown(ls, SHUT_RDWR);
        ::close(ls);
        if (th.joinable()) th.join();
    }
    static void ack(int fd, uint32_t id, uint64_t n) {
        proto::Out o;
        o.put<uint32_t>(id);
        o.put<uint64_t>(n);
        o.put<int64_t>(-1);
        o.put<uint32_t>(proto::FEAT_LOSS | proto::FEAT_RESUME);
        proto::send_frame(fd, proto::ACK, o.b);
    }
    void serve(int fd) {
        uint32_t type, id = 0;
        std::vector<uint8_t> p;
        uint64_t got = 0;
        int audio = 0;
        bool probed = false;
        while (!stop && proto::recv_frame(fd, type, p)) {
            if (type == proto::END && !probed) {
                probed = true;
                ack(fd, 0, UINT64_MAX);
                if (mode(0) == 'd') break;
                continue;
            }
            if (type == proto::VISIT) {
                std::memcpy(&id, p.data(), 4);
                if (mode(id) == 'r') {
                    ack(fd, id, proto::ACK_REFUSED);
                    break;
                }
            } else if (type == proto::AUDIO) {
                uint32_t n;
                std::memcpy(&n, p.data() + 4, 4);
                got += n;
                ++audio;
                if (mode(id) == 'n' || audio <= 3) ack(fd, id, got);
            } else if (type == proto::END) {
                if (mode(id) == 'n') ack(fd, id, UINT64_MAX);
            }
        }
        if (mode(id) == 's' && !stop) {  // hold the link, silent
            while (!stop) std::this_thread::sleep_for(std::chrono::milliseconds(50));
        }
        ::close(fd);
    }
    void run() {
        std::vector<std::thread> v;
        while (!stop) {
            int fd = ::accept(ls, nullptr, nullptr);
            if (fd < 0) break;
            ++connects;
            v.emplace_back([this, fd] { serve(fd); });
        }
        for (auto& t : v) t.join();
    }
};

static std::string make_job(const std::string& dir, uint32_t id, int frames, uint32_t n) {
    SpoolWriter w(dir, dir);
    const std::string job = SpoolWriter::job_name("v" + std::to_string(id));
    w.begin(job);
    proto::Out v;
    v.put<uint32_t>(id);
    w.frame(job, proto::VISIT, v.b);
    for (int i = 0; i < frames; ++i) w.frame(job, proto::AUDIO, audio_payload(id, n, 1));
    proto::Out e;
    e.put<uint32_t>(id);
    w.frame(job, proto::END, e.b);
    w.end(job);
    w.flush(5);
    std::this_thread::sleep_for(std::chrono::milliseconds(5));  // job names sort by start (ms)
    return job;
}

static bool job_there(const std::string& dir, const std::string& job) {
    for (auto& j : list_jobs({dir}))
        if (j.name == job) return true;
    return false;
}

int main(int argc, char** argv) {
    if (argc < 2) {
        std::fprintf(stderr, "usage: decode_route_unit DIR [REPO]  (REPO: also checks with tools/store_catchup.py)\n");
        return 2;
    }
    const std::string dir = argv[1];
    const std::string repo = argc > 2 ? argv[2] : "";
    mkdirs(dir);

    // sha256 (FIPS 180-4 examples).
    {
        Sha256 a;
        check(a.hex() == "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855", "sha256 of nothing");
        Sha256 b;
        b.update("abc", 3);
        check(b.hex() == "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad", "sha256 of abc");
        Sha256 c;
        const char* m = "abcdbcdecdefdefgefghfghighijhijkijkljklmklmnlmnomnopnopq";
        for (const char* p = m; *p; ++p) c.update(p, 1);
        check(c.hex() == "248d6a61d20638b8e5c026930c3e6039a33ce45964ff2167f6ecedd419db06c1", "sha256 fed a byte at a time");
    }

    // Hysteresis: 30 s for 60 s to hand off, 5 s for 120 s to return, 120 s at once.
    {
        Hysteresis h;
        int ev = 0;
        double t = 0;
        for (; t < 59; t += 1) ev |= h.update(t, 40) != 0;
        check(!ev && !h.on(), "no hand-off before 60 s above 30 s");
        check(h.update(60, 40) == 1 && h.on(), "hand-off after 60 s above 30 s");
        int flips = 0;
        for (t = 61; t < 400; t += 1) flips += h.update(t, (static_cast<int>(t) % 20) < 10 ? 4 : 6) != 0;
        check(flips == 0 && h.on(), "a backlog hovering at the return threshold does not flap");
        for (t = 400; t < 519; t += 1) flips += h.update(t, 2) != 0;
        check(flips == 0 && h.on(), "no return before 120 s below 5 s");
        check(h.update(520, 2) == -1 && !h.on(), "return after 120 s below 5 s");
        Hysteresis g;
        check(g.update(0, 121) == 1 && g.why().find("hard") != std::string::npos, "above 120 s: hand-off at once");
        Hysteresis k;
        int f2 = 0;
        for (t = 0; t < 600; t += 1) f2 += k.update(t, (static_cast<int>(t) % 50) < 40 ? 35 : 10) != 0;
        check(f2 == 0, "spikes above 30 s shorter than 60 s do not hand off");
    }

    // Word ledger: one word printed once, neighbours kept.
    {
        WordLedger l;
        check(l.claim(7000.0, 100.000), "a new word is claimed");
        check(!l.claim(7000.0, 100.150), "the same word from another engine is a repeat");
        check(l.claim(7000.0, 100.392), "the next word on the channel is new");
        check(l.claim(7003.0, 100.000), "the same time on another channel is new");
        double k, u;
        check(WordLedger::fields("{\"khz\":7000.000,\"unix\":1700000000.123}", k, u) && k == 7000.0 && u > 1.7e9,
              "khz and unix read from a word's JSON");
    }

    // Spool: a job that fails over mid-way reads back whole, each frame once.
    {
        const std::string sp = dir + "/spool", fb = dir + "/fallback";
        std::string job;
        {
            SpoolWriter w(sp, fb);
            job = SpoolWriter::job_name("v1");
            w.begin(job);
            proto::Out v;
            v.put<uint32_t>(1);
            w.frame(job, proto::VISIT, v.b);
            for (int i = 0; i < 10; ++i) {
                if (i == 6) {
                    w.flush(5);
                    w.fail_next_write();
                }
                w.frame(job, proto::AUDIO, audio_payload(1, 160, static_cast<int16_t>(i)));
            }
            proto::Out e;
            e.put<uint32_t>(1);
            w.frame(job, proto::END, e.b);
            w.end(job);
            check(w.flush(5), "spool writer drains");
            check(w.in_fallback(), "a failed write moves the spool to its fallback");
        }
        auto jobs = list_jobs({sp, fb});
        check(jobs.size() == 1 && jobs[0].parts.size() == 2, "one job in two parts across both directories");
        std::vector<int> seen;
        int visits = 0, ends = 0;
        if (!jobs.empty())
            read_job(jobs[0], [&](uint32_t t, std::vector<uint8_t>& p) {
                if (t == proto::VISIT) ++visits;
                if (t == proto::END) ++ends;
                if (t == proto::AUDIO) seen.push_back(static_cast<int16_t>(p[9] | (p[10] << 8)));
            });
        bool order = seen.size() == 10;
        for (size_t i = 0; order && i < seen.size(); ++i) order = seen[i] == static_cast<int>(i);
        check(visits == 1 && ends == 1 && order, "every frame read once, in order, across the failover");
        if (!jobs.empty()) remove_job(jobs[0]);
        check(list_jobs({sp, fb}).empty(), "a removed job is gone from both directories");
    }

    // Spool: a directory that cannot be created at all: the job is whole in the fallback.
    {
        const std::string blocker = dir + "/file";
        FILE* bf = std::fopen(blocker.c_str(), "w");
        std::fclose(bf);
        const std::string fb = dir + "/fallback3";
        {
            SpoolWriter w(blocker + "/spool", fb);
            const std::string job = SpoolWriter::job_name("v3");
            w.begin(job);
            w.frame(job, proto::AUDIO, audio_payload(3, 160, 7));
            w.end(job);
            w.flush(5);
        }
        auto jobs = list_jobs({blocker + "/spool", fb});
        check(jobs.size() == 1 && jobs[0].parts.size() == 1 && jobs[0].parts[0].find(".p00.galf") != std::string::npos,
              "a spool that cannot be created at all: the job is ready, whole, in the fallback");
    }

    // Spool: a job a crash left open (.part) is not ready until adopted, then drains.
    {
        const std::string sp = dir + "/spool2";
        mkdirs(sp);
        FILE* f = std::fopen((sp + "/j0000000000001-v9.p00.galf.part").c_str(), "wb");
        uint64_t seq = 1;
        uint32_t h[3] = {proto::MAGIC, proto::VISIT, 4};
        uint32_t id = 9;
        std::fwrite(&seq, 8, 1, f);
        std::fwrite(h, 12, 1, f);
        std::fwrite(&id, 4, 1, f);
        std::fclose(f);
        check(list_jobs({sp}).empty(), "an open job is not drained");
        check(adopt_orphans({sp}) == 1 && list_jobs({sp}).size() == 1, "a crash's open job is adopted at start");
    }

    // FILE frames and the station's FileSink.
    {
        const std::string src = dir + "/src", out = dir + "/out", ofb = dir + "/out-fallback";
        mkdirs(src);
        std::string data(700000, 'x');
        for (size_t i = 0; i < data.size(); ++i) data[i] = static_cast<char>(i * 31);
        FILE* f = std::fopen((src + "/cap.wav").c_str(), "wb");
        std::fwrite(data.data(), 1, data.size(), f);
        std::fclose(f);
        std::vector<std::string> done;
        FileSink sink(out, ofb, [&](const std::string& n, const std::string&) { done.push_back(n); });
        std::vector<std::vector<uint8_t>> frames;
        send_file(proto::FILE_RESULT, src + "/cap.wav", "cap.wav", [&](uint32_t, const std::vector<uint8_t>& b) {
            frames.push_back(b);
            return true;
        });
        check(frames.size() == 3, "a 700 kB file goes in three chunks");
        std::vector<uint8_t> ack;
        for (auto& fr : frames) sink.frame(fr, ack);
        uint8_t kind;
        std::string name;
        bool ok = false;
        check(!ack.empty() && parse_file_ack(ack, kind, name, ok) && ok && name == "cap.wav", "a whole file is acknowledged ok");
        check(Sha256::file_hex(out + "/cap.wav") == Sha256::file_hex(src + "/cap.wav"), "the kept file matches the sent one");
        check(!file_exists(out + "/.cap.wav.part"), "no .part is left behind");
        // The same file again (an ack lost on the way): kept once.
        for (auto& fr : frames) sink.frame(fr, ack);
        size_t kept = 0;
        for (auto& n : list_dir(out)) kept += n[0] != '.';
        check(kept == 1, "a file sent twice is kept once");
        // A corrupted chunk: refused, nothing kept, asked for again.
        auto bad = frames;
        bad[1][bad[1].size() - 1] ^= 1;
        FileMsg m;
        parse_file(bad[0], m);
        auto rename = [&](std::vector<uint8_t>& b) {  // the same frames under another name
            FileMsg x;
            parse_file(b, x);
            b = file_frame(x.kind, "other.wav", x.total, x.offset, x.last, x.sha, x.data, x.n);
        };
        for (auto& b : bad) rename(b);
        for (auto& fr : bad) sink.frame(fr, ack);
        check(parse_file_ack(ack, kind, name, ok) && !ok && !file_exists(out + "/other.wav"),
              "a file whose sha256 does not match is refused and not kept");
        check(done.size() == 2, "on_done runs for each file kept");
        // A name that is not plain is not taken.
        auto evil = file_frame(0, "../x", 1, 0, true, std::string(64, '0'), reinterpret_cast<const uint8_t*>("a"), 1);
        sink.frame(evil, ack);
        check(ack.empty() && !file_exists(dir + "/x"), "a name with a path in it is ignored");
    }

    // The spool syncs a job's part before it closes it (a removed fsync is a lost job on power loss).
    {
        const std::string sp = dir + "/spool5";
        const uint64_t before = fsync_count().load(), dbefore = fsync_dir_count().load();
        {
            SpoolWriter w(sp, sp);
            const std::string job = SpoolWriter::job_name("v5");
            w.begin(job);
            w.frame(job, proto::AUDIO, audio_payload(5, 160, 1));
            w.end(job);
            w.flush(5);
        }
        check(fsync_count().load() > before, "a spool job's part is fsynced before it is closed");
        check(fsync_dir_count().load() > dbefore, "and its directory after the rename");
    }

    // A word noted for a job (ale-scan's own decoders on a spooled visit) is in JOB.words, synced.
    {
        const std::string sp = dir + "/spool6";
        std::string job;
        const uint64_t before = fsync_count().load();
        {
            SpoolWriter w(sp, sp);
            job = SpoolWriter::job_name("v6");
            w.begin(job);
            w.note_word(job, 7000.0, 1795564810.25);
            w.end(job);
            w.flush(5);
        }
        auto jobs = list_jobs({sp});
        std::string words;
        if (!jobs.empty())
            if (FILE* f = std::fopen(jobs[0].words.c_str(), "r")) {
                char b[128] = {};
                if (std::fgets(b, sizeof b, f)) words = b;
                std::fclose(f);
            }
        check(words.find("7000.000 1795564810.250") == 0, "a noted word is in JOB.words");
        check(fsync_count().load() >= before + 2, "JOB.words is synced as well as the part");
        check(!jobs.empty() && jobs[0].all_words.size() == 1, "JOB.words is looked for in every spool directory");
        if (!jobs.empty()) remove_job(jobs[0]);
        check(list_dir(sp).empty(), "removing the job removes its words");
    }

    // Both the spool and its fallback unusable: spooling stops, memory stays bounded.
    {
        const std::string blk = dir + "/blk";
        FILE* bf = std::fopen(blk.c_str(), "w");
        std::fclose(bf);
        SpoolWriter w(blk + "/a", blk + "/b");
        const std::string job = SpoolWriter::job_name("v7");
        w.begin(job);
        w.flush(5);
        check(w.broken(), "a spool whose fallback fails too is broken");
        for (int i = 0; i < 1000; ++i) w.frame(job, proto::AUDIO, audio_payload(7, 160, 1));
        check(w.flush(1), "frames given to a broken spool are dropped, not queued");
        w.request_stop();
        check(w.stopped_within(5), "a writer stops when asked");
    }

    // A job with no VISIT (a crash before its first frame) is removed at start.
    {
        const std::string sp = dir + "/spool8";
        mkdirs(sp);
        FILE* f = std::fopen((sp + "/j0000000000002-v1.p00.galf").c_str(), "wb");
        std::fclose(f);
        FILE* g = std::fopen((sp + "/j0000000000003-v2.p00.galf").c_str(), "wb");
        uint64_t seq = 1;
        uint32_t h[3] = {proto::MAGIC, proto::VISIT, 4};
        uint32_t id = 2;
        std::fwrite(&seq, 8, 1, g);
        std::fwrite(h, 12, 1, g);
        std::fwrite(&id, 4, 1, g);
        std::fclose(g);
        check(drop_empty_jobs({sp}) == 1, "the empty job is removed");
        check(list_jobs({sp}).size() == 1, "the job with a visit stays");
        auto jobs = list_jobs({sp});
        set_aside(jobs[0], "test");
        check(list_jobs({sp}).empty() && file_exists(sp + "/bad/j0000000000003-v2.p00.galf"),
              "a job set aside is in bad/ and out of the drain");
    }

    // A capture's stem; a name clash gives every file of the capture the same .dupN.
    {
        auto a = split_stem("20231114T221401Z_5010.0kHz.modems.json");
        check(a.first == "20231114T221401Z_5010.0kHz" && a.second == ".modems.json", "a capture's stem holds its dotted tag");
        auto b = split_stem("other.name.txt");
        check(b.first == "other.name" && b.second == ".txt", "another name's stem ends at its last dot");
        const std::string out = dir + "/out-dup", src = dir + "/src-dup";
        mkdirs(out);
        mkdirs(src);
        const std::string st = "20231114T221401Z_5010.0kHz";
        for (const char* ext : {".wav", ".modems.json"}) {
            FILE* o = std::fopen((out + "/" + st + ext).c_str(), "w");
            std::fputs("old", o);
            std::fclose(o);
            FILE* n = std::fopen((src + "/" + st + ext).c_str(), "w");
            std::fputs("new", n);
            std::fclose(n);
        }
        FileSink sink(out, "", nullptr);
        std::vector<uint8_t> ack;
        const uint64_t dbefore = fsync_dir_count().load();
        for (const char* ext : {".wav", ".modems.json"}) {
            const std::string name = st + ext;
            send_file(proto::FILE_RESULT, src + "/" + name, name, [&](uint32_t, const std::vector<uint8_t>& fr) {
                sink.frame(fr, ack);
                return true;
            });
        }
        check(file_exists(out + "/" + st + ".dup2.wav") && file_exists(out + "/" + st + ".dup2.modems.json"),
              "a clash gives STEM.dup2.wav and STEM.dup2.modems.json, which pair");
        check(fsync_dir_count().load() >= dbefore + 2, "the results directory is synced before each FILE_ACK");
    }

    // A job that cannot be read is not dropped as empty.
    if (::geteuid() != 0) {
        const std::string sp = dir + "/spool9";
        const std::string job = make_job(sp, 9, 2, 160);
        auto jobs = list_jobs({sp});
        ::chmod(jobs[0].parts[0].c_str(), 0);
        check(drop_empty_jobs({sp}) == 0 && job_there(sp, job), "an unreadable job is left, not dropped as empty");
        ::chmod(jobs[0].parts[0].c_str(), 0644);
    }

    // A word noted after the job's end still goes in its list (the last word of a visit).
    {
        const std::string sp = dir + "/spool10";
        std::string job;
        {
            SpoolWriter w(sp, sp);
            job = SpoolWriter::job_name("v10");
            w.begin(job);
            proto::Out v;
            v.put<uint32_t>(10);
            w.frame(job, proto::VISIT, v.b);
            w.end(job);
            w.note_word(job, 7000.0, 1795564899.5);
            w.flush(5);
        }
        auto jobs = list_jobs({sp});
        std::string words;
        if (!jobs.empty())
            if (FILE* f = std::fopen(jobs[0].words.c_str(), "r")) {
                char b[128] = {};
                if (std::fgets(b, sizeof b, f)) words = b;
                std::fclose(f);
            }
        check(words.find("7000.000 1795564899.500") == 0, "a word noted after the job's end is in JOB.words");
    }

    // Jobs set aside in bad/ go back to the drain at the next start.
    {
        const std::string sp = dir + "/spool11";
        const std::string job = make_job(sp, 11, 1, 160);
        set_aside(list_jobs({sp})[0], "test");
        check(!job_there(sp, job) && requeue_bad({sp}) == 1 && job_there(sp, job), "bad/ is retried at the next start");
    }

    // A capture's .dupN choice is kept on disk: a new sink (a restart) pairs the rest.
    {
        const std::string out = dir + "/out-dupmap", src = dir + "/src-dupmap";
        mkdirs(out);
        mkdirs(src);
        const std::string st = "20231114T221500Z_5010.0kHz";
        auto put = [](const std::string& p, const char* t) {
            FILE* f = std::fopen(p.c_str(), "w");
            std::fputs(t, f);
            std::fclose(f);
        };
        put(out + "/" + st + ".wav", "station");  // the station's own capture of that stem
        for (const char* ext : {".json", ".wav", ".modems.json", ".done"}) put(src + "/" + st + ext, ext);
        auto send = [&](FileSink& sink, const char* ext, uint8_t kind) {
            std::vector<uint8_t> ack;
            const std::string name = st + ext;
            send_file(kind, src + "/" + name, name, [&](uint32_t, const std::vector<uint8_t>& fr) {
                sink.frame(fr, ack);
                return true;
            });
        };
        {
            FileSink a(out, "", nullptr);
            send(a, ".json", proto::FILE_RESULT);
        }
        check(fsync_dir_last() == out, "FileSink syncs its own directory (not its parent)");
        {
            FileSink b(out, "", nullptr);  // a restart
            send(b, ".wav", proto::FILE_RESULT);
            send(b, ".modems.json", proto::FILE_RESULT);
            send(b, ".done", proto::FILE_RESULT);
        }
        check(file_exists(out + "/" + st + ".dup2.json") && file_exists(out + "/" + st + ".dup2.wav")
              && file_exists(out + "/" + st + ".dup2.modems.json"),
              "the engine's capture of a stem the station has pairs as STEM.dup2.*, across a restart");
        check(file_exists(out + "/" + st + ".wav"), "the station's own capture is untouched");
        FileSink c(out, "", nullptr);
        put(src + "/" + st + ".modems.json", "verdict");
        send(c, ".modems.json", proto::FILE_VERDICT);
        check(file_exists(out + "/" + st + ".modems.json"), "a verdict job's file goes beside the station's capture");
    }

    // STEM.dupN is a stem of its own, and a late verdict after STEM.done still pairs.
    {
        auto d2 = split_stem("20231114T221500Z_5010.0kHz.dup2.modems.json");
        check(d2.first == "20231114T221500Z_5010.0kHz.dup2" && d2.second == ".modems.json", "STEM.dup2 is a stem of its own");
        auto d3 = split_stem("20231114T221500Z_5010.0kHz.duplicate.json");
        check(d3.first == "20231114T221500Z_5010.0kHz", "only .dup and digits make a dup stem");
        const std::string out = dir + "/out-late", src = dir + "/src-late";
        mkdirs(out);
        mkdirs(src);
        const std::string st = "20231114T221600Z_5010.0kHz";
        auto put = [](const std::string& p, const char* t) {
            FILE* f = std::fopen(p.c_str(), "w");
            std::fputs(t, f);
            std::fclose(f);
        };
        put(out + "/" + st + ".wav", "station");
        for (const char* ext : {".json", ".wav", ".done", ".m110a.json"}) put(src + "/" + st + ext, ext);
        auto send = [&](const char* ext) {
            FileSink sink(out, "", nullptr);  // a new sink each time: a restart between files
            std::vector<uint8_t> ack;
            const std::string name = st + ext;
            send_file(proto::FILE_RESULT, src + "/" + name, name, [&](uint32_t, const std::vector<uint8_t>& fr) {
                sink.frame(fr, ack);
                return true;
            });
        };
        for (const char* ext : {".json", ".wav", ".done", ".m110a.json"}) send(ext);
        check(file_exists(out + "/" + st + ".dup2.m110a.json") && !file_exists(out + "/" + st + ".dup3.m110a.json"),
              "a verdict after STEM.done pairs with its capture (STEM.dup2.*)");
        // No clash: the capture went in plain, and its late verdict goes in plain too.
        const std::string out2 = dir + "/out-late2";
        mkdirs(out2);
        for (const char* ext : {".json", ".wav", ".done", ".m110a.json"}) {
            FileSink sink(out2, "", nullptr);
            std::vector<uint8_t> ack;
            const std::string name = st + ext;
            send_file(proto::FILE_RESULT, src + "/" + name, name, [&](uint32_t, const std::vector<uint8_t>& fr) {
                sink.frame(fr, ack);
                return true;
            });
        }
        check(file_exists(out2 + "/" + st + ".m110a.json") && !file_exists(out2 + "/" + st + ".dup2.m110a.json"),
              "a capture with no clash: its verdict after STEM.done goes in beside it, plain");
    }

    // The drainer leaves a job it cannot read (now), and sets nothing aside while stopping.
    if (::geteuid() != 0) {
        const std::string sp = dir + "/spool15";
        const std::string job = make_job(sp, 5, 2, 1600);
        auto jobs = list_jobs({sp});
        ::chmod(jobs[0].parts[0].c_str(), 0);
        FakeEngine fe([](uint32_t) { return 'n'; });
        Drainer::Config c;
        c.dirs = {sp};
        c.offsets = {0};
        c.target = [&] { return "127.0.0.1:" + std::to_string(fe.port); };
        c.print = [](const std::string&) { return true; };
        c.retry_s = 0.2;
        {
            Drainer dr(c);
            std::this_thread::sleep_for(std::chrono::seconds(2));
            dr.request_stop();
            dr.stopped_within(10);
        }
        ::chmod(jobs[0].parts[0].c_str(), 0644);
        check(job_there(sp, job) && !file_exists(sp + "/bad"), "a job that cannot be read is left, not set aside as empty");
    }
    {
        const std::string sp = dir + "/spool16";
        const std::string job = make_job(sp, 6, 200, 16000);  // long: still going when the stop comes
        FakeEngine fe([](uint32_t) { return 's'; });
        Drainer::Config c;
        c.dirs = {sp};
        c.offsets = {0};
        c.target = [&] { return "127.0.0.1:" + std::to_string(fe.port); };
        c.print = [](const std::string&) { return true; };
        {
            Drainer dr(c);
            std::this_thread::sleep_for(std::chrono::milliseconds(500));
            dr.request_stop();
            dr.stopped_within(10);
        }
        check(job_there(sp, job) && !file_exists(sp + "/bad"), "a drain cut by a stop sets nothing aside");
    }

    // A capture never opens a file that is there: its WAV is created exclusively, and on a
    // clash it takes STEM.dup2 (a verdict job's WAV of the same stem stays whole).
    {
        const std::string cd = dir + "/caps-excl";
        mkdirs(cd);
        for (int sec = 15; sec <= 25; ++sec) {  // every second the capture could start in
            char n[128];
            std::snprintf(n, sizeof n, "%s/20231114T2213%02dZ_5010.0kHz.wav", cd.c_str(), sec);
            FILE* f = std::fopen(n, "w");
            std::fputs("job", f);
            std::fclose(f);
        }
        {
            DataCapture dc;
            dc.force("NET");
            std::vector<int16_t> z(8000, 0);
            for (uint64_t i = 0; i < 4; ++i) dc.push(z.data(), z.size(), i * 8000, 1700000000.0, cd, "5010.0kHz", "", false);
        }
        int intact = 0, dups = 0;
        for (auto& n : list_dir(cd)) {
            if (n.find(".dup2.wav") != std::string::npos) ++dups;
            else if (ends_with(n, ".wav") && file_size(cd + "/" + n) == 3) ++intact;
        }
        check(intact == 11 && dups == 1, "a capture whose name is taken goes to STEM.dup2, the file there untouched");
    }

    // A name taken before the file's last frame is not replaced. (The window between place()
    // and the link cannot be forced from here; link() failing on an existing name guards it.)
    {
        const std::string out = dir + "/out-race", src = dir + "/src-race";
        mkdirs(out);
        mkdirs(src);
        FILE* f = std::fopen((src + "/r.json").c_str(), "w");
        std::fputs("incoming", f);
        std::fclose(f);
        FileSink sink(out, "", nullptr);
        std::vector<std::vector<uint8_t>> frames;
        send_file(proto::FILE_VERDICT, src + "/r.json", "r.json", [&](uint32_t, const std::vector<uint8_t>& b) {
            frames.push_back(b);
            return true;
        });
        std::vector<uint8_t> ack;
        // The last frame completes the file; just before it, someone else's r.json appears.
        for (size_t i = 0; i + 1 < frames.size(); ++i) sink.frame(frames[i], ack);
        FILE* g = std::fopen((out + "/r.json").c_str(), "w");
        std::fputs("theirs", g);
        std::fclose(g);
        sink.frame(frames.back(), ack);
        char b[32] = {};
        FILE* h = std::fopen((out + "/r.json").c_str(), "r");
        if (h) { if (!std::fgets(b, sizeof b, h)) b[0] = 0; std::fclose(h); }
        check(std::string(b) == "theirs" && file_exists(out + "/r.dup2.json"),
              "a name taken before the file's last frame is not replaced (it goes in as .dup2)");
    }

    // Both writers of a store's .dupmap, together (R1): munin's STEM comes back first through
    // FileSink and takes the plain stem; then the catch-up (tools/store_catchup.py) moves the
    // station's own STEM in from the fallback: it goes in as STEM.dup2, not stranded.
    if (!repo.empty()) {
        const std::string store = dir + "/r1-store", fb = dir + "/r1-fallback", src = dir + "/r1-src";
        mkdirs(store);
        mkdirs(fb);
        mkdirs(src);
        const std::string st = "20231114T221700Z_5010.0kHz";
        auto put = [](const std::string& p, const char* t) {
            FILE* f = std::fopen(p.c_str(), "w");
            std::fputs(t, f);
            std::fclose(f);
        };
        for (const char* ext : {".json", ".wav"}) put(src + "/" + st + ext, "munin");
        {
            FileSink sink(store, "", nullptr);
            for (const char* ext : {".json", ".wav"}) {
                std::vector<uint8_t> ack;
                const std::string name = st + ext;
                send_file(proto::FILE_RESULT, src + "/" + name, name, [&](uint32_t, const std::vector<uint8_t>& fr) {
                    sink.frame(fr, ack);
                    return true;
                });
            }
        }
        for (const char* ext : {".json", ".wav"}) put(fb + "/" + st + ext, "station");
        const std::string cmd = "python3 -I '" + repo + "/tools/store_catchup.py' --captures '" + fb + "' '" + store +
                                "' --no-settle > /dev/null 2>&1";
        const int rc = std::system(cmd.c_str());
        auto read = [](const std::string& p) {
            char b[32] = {};
            if (FILE* f = std::fopen(p.c_str(), "r")) {
                if (!std::fgets(b, sizeof b, f)) b[0] = 0;
                std::fclose(f);
            }
            return std::string(b);
        };
        check(rc == 0 && read(store + "/" + st + ".dup2.wav") == "station" && read(store + "/" + st + ".wav") == "munin"
              && list_dir(fb).empty(),
              "FileSink and the catch-up share the .dupmap: the station's STEM after munin's goes in as STEM.dup2");
        // And munin's late verdict, through FileSink, goes beside munin's capture.
        put(src + "/" + st + ".modems.json", "munin verdict");
        {
            FileSink sink(store, "", nullptr);
            std::vector<uint8_t> ack;
            const std::string name = st + ".modems.json";
            send_file(proto::FILE_RESULT, src + "/" + name, name, [&](uint32_t, const std::vector<uint8_t>& fr) {
                sink.frame(fr, ack);
                return true;
            });
        }
        check(read(store + "/" + st + ".modems.json") == "munin verdict", "munin's late verdict goes beside munin's capture");
        // A verdict job's result (FILE_VERDICT, the station's) joins the station's own capture
        // (STEM.dup2 here), not munin's, and munin's own later verdict stays beside munin's.
        put(src + "/v.modems.json", "station verdict");
        {
            FileSink sink(store, "", nullptr);
            std::vector<uint8_t> ack;
            send_file(proto::FILE_VERDICT, src + "/v.modems.json", st + ".modems.json",
                      [&](uint32_t, const std::vector<uint8_t>& fr) {
                          sink.frame(fr, ack);
                          return true;
                      });
        }
        check(read(store + "/" + st + ".dup2.modems.json") == "station verdict"
                  && read(store + "/" + st + ".modems.json") == "munin verdict",
              "a verdict job's result joins the station's own capture, munin's verdict stays with munin's");
        // The other order, on a fresh results directory: the station's verdict before munin's
        // capture of that stem (no capture of the station's there): munin's goes apart, whole.
        const std::string r2 = dir + "/r1-results2";
        mkdirs(r2);
        auto send_to = [&](const std::string& d, uint8_t kind, const std::string& path, const std::string& name) {
            FileSink sink(d, "", nullptr);
            std::vector<uint8_t> ack;
            send_file(kind, path, name, [&](uint32_t, const std::vector<uint8_t>& fr) {
                sink.frame(fr, ack);
                return true;
            });
        };
        send_to(r2, proto::FILE_VERDICT, src + "/v.modems.json", st + ".modems.json");
        for (const char* ext : {".json", ".wav", ".modems.json"}) send_to(r2, proto::FILE_RESULT, src + "/" + st + ext, st + ext);
        check(read(r2 + "/" + st + ".modems.json") == "station verdict" && read(r2 + "/" + st + ".dup2.wav") == "munin"
                  && read(r2 + "/" + st + ".dup2.modems.json") == "munin verdict",
              "a verdict before munin's capture of that stem: munin's goes in whole as STEM.dup2");
    }

    // The drainer: a job whose engine stops acknowledging mid-job times out and waits; the
    // next job goes meanwhile.
    {
        const std::string sp = dir + "/spool12";
        const std::string a = make_job(sp, 1, 16, 16000), b = make_job(sp, 2, 2, 1600);
        FakeEngine fe([](uint32_t id) { return id == 1 ? 's' : 'n'; });
        std::vector<std::string> printed;
        Drainer::Config c;
        c.dirs = {sp};
        c.offsets = {0};
        c.target = [&] { return "127.0.0.1:" + std::to_string(fe.port); };
        c.print = [](const std::string&) { return true; };
        c.stall_s = 2;
        c.retry_s = 60;
        Drainer dr(c);
        const double t0 = mono_s();
        while (job_there(sp, b) && mono_s() - t0 < 20) std::this_thread::sleep_for(std::chrono::milliseconds(100));
        check(!job_there(sp, b), "a job behind a stalled one drains (the stall times out)");
        check(job_there(sp, a) && !file_exists(sp + "/bad"), "the stalled job waits to be sent again, not set aside");
        dr.request_stop();
        check(dr.stopped_within(10), "the drainer stops");
    }

    // An engine that drops every link after the probe (crash looping) does not send a good
    // job to bad/; an engine that refuses it (ACK_REFUSED) does, after two refusals.
    {
        const std::string sp = dir + "/spool13";
        const std::string job = make_job(sp, 3, 2, 1600);
        FakeEngine fe([](uint32_t) { return 'd'; });
        Drainer::Config c;
        c.dirs = {sp};
        c.offsets = {0};
        c.target = [&] { return "127.0.0.1:" + std::to_string(fe.port); };
        c.print = [](const std::string&) { return true; };
        c.retry_s = 0.2;
        Drainer dr(c);
        const double t0 = mono_s();
        while (fe.connects.load() < 4 && mono_s() - t0 < 30) std::this_thread::sleep_for(std::chrono::milliseconds(100));
        dr.request_stop();
        dr.stopped_within(10);
        check(fe.connects.load() >= 4 && job_there(sp, job), "a crash-looping engine does not set a good job aside");
    }
    {
        const std::string sp = dir + "/spool14";
        const std::string job = make_job(sp, 4, 2, 1600);
        FakeEngine fe([](uint32_t id) { return id == 4 ? 'r' : 'n'; });
        Drainer::Config c;
        c.dirs = {sp};
        c.offsets = {0};
        c.target = [&] { return "127.0.0.1:" + std::to_string(fe.port); };
        c.print = [](const std::string&) { return true; };
        c.retry_s = 0.2;
        Drainer dr(c);
        const double t0 = mono_s();
        while (job_there(sp, job) && mono_s() - t0 < 20) std::this_thread::sleep_for(std::chrono::milliseconds(100));
        dr.request_stop();
        dr.stopped_within(10);
        bool in_bad = false;
        for (auto& n : list_dir(sp + "/bad")) in_bad = in_bad || n.find(job) == 0;
        check(in_bad, "a job the engine refuses is set aside in bad/");
    }

    std::printf("decode_route_unit: %s (%d checks%s)\n", fails ? "FAIL" : "PASS", checks,
                fails ? (", " + std::to_string(fails) + " failed").c_str() : "");
    return fails ? 1 : 0;
}
