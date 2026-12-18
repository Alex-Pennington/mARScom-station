// SPDX-License-Identifier: GPL-3.0-or-later
// Pairs PPS edges with the GPS second they mark, and tracks the PPS period.
//
// Plain C++ with no Arduino dependency, so the host tests can compile it.
// All times are the device's local microsecond counter (64-bit).
//
// Pairing rule. A u-blox receiver raises PPS at the top of each UTC second,
// then sends that second's NMEA burst (RMC first by default) a little later.
// So an RMC whose time is hh:mm:ss.000 names the most recent edge, provided
// that edge is less than one second old and not yet named.
#pragma once
#include <stdint.h>
#include "nmea.h"

struct PpsLine {
  int64_t gps_unix;   // UTC second the edge marks; 0 when unknown
  uint64_t edge_us;   // local counter at the edge
  uint8_t fix;        // 1 = RMC status A for that second
  int8_t sats;        // satellites from the last GGA, -1 unknown
  uint32_t period_us; // local us since the previous edge; 0 unknown
};

class PpsCore {
 public:
  static const uint32_t MIN_GAP_US = 500000;    // edges closer than this are glitches
  static const uint32_t PAIR_WINDOW_US = 1000000;
  static const uint32_t GIVE_UP_US = 1100000;   // report unnamed after this
  static const uint32_t PERIOD_MAX_US = 1500000;

  // A rising edge was captured at t_us. If an older edge was still waiting
  // for its NMEA second, returns true and fills *out with it, unnamed.
  bool on_edge(uint64_t t_us, PpsLine *out) {
    if (have_edge_ && t_us - edge_us_ < MIN_GAP_US) {
      glitches_++;
      return false;
    }
    bool flushed = false;
    if (pending_) {
      fill(out, 0, false);
      flushed = true;
    }
    uint32_t period = 0;
    if (have_edge_ && t_us - edge_us_ < PERIOD_MAX_US)
      period = (uint32_t)(t_us - edge_us_);
    edge_us_ = t_us;
    period_us_ = period;
    have_edge_ = true;
    pending_ = true;
    count_++;
    return flushed;
  }

  // A parsed NMEA sentence arrived at now_us. Returns true and fills *out
  // when it names the pending edge.
  bool on_nmea(nmea::Kind kind, const nmea::Fix &f, uint64_t now_us,
               PpsLine *out) {
    if (kind == nmea::GGA) {
      sats_ = f.sats;
      gga_fix_ = f.valid;
      return false;
    }
    if (kind != nmea::RMC && kind != nmea::ZDA) return false;
    if (kind == nmea::RMC) rmc_fix_ = f.valid;
    last_nmea_us_ = now_us;
    have_nmea_ = true;
    if (!pending_) return false;
    if (now_us - edge_us_ >= PAIR_WINDOW_US) return false;
    if (!f.time_ok || f.ms != 0) return false;
    int64_t sec = nmea::unix_seconds(f);
    if (sec < 0) return false;
    bool fix = (kind == nmea::RMC) ? f.valid : rmc_fix_;
    fill(out, fix ? sec : 0, fix);
    return true;
  }

  // Call often. Returns true and fills *out for an edge nobody named.
  bool poll(uint64_t now_us, PpsLine *out) {
    if (pending_ && now_us - edge_us_ >= GIVE_UP_US) {
      fill(out, 0, false);
      return true;
    }
    return false;
  }

  uint32_t count() const { return count_; }
  uint32_t glitches() const { return glitches_; }
  int8_t sats() const { return sats_; }
  bool fix() const { return rmc_fix_; }
  // ms since the last RMC/ZDA, or -1 if none yet.
  int32_t nmea_age_ms(uint64_t now_us) const {
    if (!have_nmea_) return -1;
    uint64_t a = (now_us - last_nmea_us_) / 1000;
    return a > 2000000000ULL ? 2000000000 : (int32_t)a;
  }

 private:
  uint64_t edge_us_ = 0;
  uint32_t period_us_ = 0;
  bool have_edge_ = false;
  bool pending_ = false;
  uint32_t count_ = 0, glitches_ = 0;
  int8_t sats_ = -1;
  bool gga_fix_ = false, rmc_fix_ = false;
  uint64_t last_nmea_us_ = 0;
  bool have_nmea_ = false;

  void fill(PpsLine *out, int64_t sec, bool fix) {
    out->gps_unix = sec;
    out->edge_us = edge_us_;
    out->fix = fix ? 1 : 0;
    out->sats = sats_;
    out->period_us = period_us_;
    pending_ = false;
  }
};
