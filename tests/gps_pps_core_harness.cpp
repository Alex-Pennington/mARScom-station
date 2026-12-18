// SPDX-License-Identifier: GPL-3.0-or-later
// Host harness for the GPS PPS firmware's portable parts (nmea.h, pps_core.h).
// Built and driven by tests/test_gps_pps_firmware.py.
//
// stdin, one command per line:
//   N <now_us> <sentence>   feed an NMEA sentence (CR LF added)
//   B <now_us> <bytes>      feed raw bytes with no CR LF added
//   E <t_us>                a PPS edge
//   Q <now_us>              poll for an unnamed edge
//   L <now_us>              the RX pin was seen low (a start bit or 0 bit)
//   (N and B also feed each byte to the burst tracker at now_us)
// stdout:
//   K <kind> <unix|-1> <valid> <sats>   for each completed sentence
//   P <gps_unix> <edge_us> <fix> <sats> <period_us>
//   M <gps_unix> <start_us> <byte_us> <fix> <sats>   burst mark
//   O <bytes> <dur_us> <ids...>          shape of a finished burst
//   X bad=<n>                            at end of input
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <string_view>
#include "nmea.h"
#include "pps_core.h"
#include "burst.h"

static void print_p(const PpsLine &p) {
  std::printf("P %lld %llu %u %d %u\n", (long long)p.gps_unix,
              (unsigned long long)p.edge_us, (unsigned)p.fix, (int)p.sats,
              (unsigned)p.period_us);
}

int main() {
  nmea::Parser parser;
  PpsCore core;
  BurstTracker burst;
  char line[512];
  while (std::fgets(line, sizeof line, stdin)) {
    size_t n = std::strlen(line);
    while (n && (line[n - 1] == '\n' || line[n - 1] == '\r')) line[--n] = 0;
    if (n < 2) continue;
    char cmd = line[0];
    char *rest = line + 2;
    char *end;
    unsigned long long t = std::strtoull(rest, &end, 10);
    PpsLine p;
    if (cmd == 'E') {
      if (core.on_edge(t, &p)) print_p(p);
    } else if (cmd == 'Q') {
      if (core.poll(t, &p)) print_p(p);
    } else if (cmd == 'L') {
      burst.on_level(t, true);
    } else if (cmd == 'N' || cmd == 'B') {
      const char *s = (*end == ' ') ? end + 1 : end;
      std::string_view sv(s);
      auto feed = [&](char c) {
        burst.on_byte(t);
        nmea::Kind k = parser.feed(c);
        if (k == nmea::NONE) return;
        const nmea::Fix &f = parser.last();
        long long u = (k == nmea::RMC || k == nmea::GGA || k == nmea::ZDA)
                          ? (long long)nmea::unix_seconds(f) : -1;
        std::printf("K %d %lld %d %d\n", (int)k, u, f.valid ? 1 : 0, (int)f.sats);
        if (k == nmea::RMC || k == nmea::GGA || k == nmea::ZDA)
          if (core.on_nmea(k, f, t, &p)) print_p(p);
        if (k != nmea::BAD) {
          long long sec = (k == nmea::RMC && f.time_ok && f.ms == 0) ? u : -1;
          NmeaMark m;
          if (burst.on_sentence(parser.last_id(), k == nmea::RMC, sec,
                                k == nmea::RMC && f.valid, core.sats(), &m))
            std::printf("M %lld %llu %llu %u %d\n", (long long)m.gps_unix,
                        (unsigned long long)m.start_us,
                        (unsigned long long)m.byte_us, (unsigned)m.fix,
                        (int)m.sats);
        }
        uint32_t bytes, dur;
        uint8_t nid;
        const char (*ids)[7];
        if (burst.take_finished(&bytes, &dur, &nid, &ids)) {
          std::printf("O %u %u", (unsigned)bytes, (unsigned)dur);
          for (uint8_t i = 0; i < nid; i++) std::printf(" %s", ids[i]);
          std::printf("\n");
        }
      };
      for (char c : sv) feed(c);
      if (cmd == 'N') { feed('\r'); feed('\n'); }
    }
  }
  std::printf("X bad=%u\n", (unsigned)parser.bad_count());
  return 0;
}
