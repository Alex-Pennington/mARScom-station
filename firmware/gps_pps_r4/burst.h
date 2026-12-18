// SPDX-License-Identifier: GPL-3.0-or-later
// NMEA burst-start time mark: a stand-in for PPS on a GPS board with no PPS pin.
//
// Plain C++ with no Arduino dependency, so the host tests can compile it.
// All times are the device's local microsecond counter.
//
// A u-blox receiver sends one burst of NMEA sentences per second, some time
// after the top of the second, then the line goes quiet. The first start bit
// after a quiet gap marks the burst. The firmware polls the RX pin level in
// its main loop, so the mark carries the loop's polling delay (the S line
// reports the worst loop gap). The first byte's arrival in the UART buffer is
// kept too: it comes one character time later (10 bits, 1.04 ms at 9600 baud).
//
// The burst is named by the RMC (hh:mm:ss.000) it contains.
#pragma once
#include <stdint.h>
#include <string.h>

struct NmeaMark {
  int64_t gps_unix;   // second named by the burst's RMC; 0 if none or no fix
  uint64_t start_us;  // first low level seen on the RX pin after a quiet gap
  uint64_t byte_us;   // first byte of the burst seen in the UART buffer; 0 none
  uint8_t fix;        // RMC status A
  int8_t sats;        // satellites from the last GGA, -1 unknown
};

class BurstTracker {
 public:
  static const uint32_t IDLE_US = 100000;  // quiet gap that separates bursts
  static const uint8_t MAX_IDS = 12;

  // Every loop pass, with the RX pin level (true = low = start bit or 0 bit).
  void on_level(uint64_t now, bool low) {
    if (!low) return;
    if (!have_low_ || now - last_low_ >= IDLE_US) begin(now);
    last_low_ = now;
    have_low_ = true;
  }

  // A byte was taken from the UART buffer.
  void on_byte(uint64_t now) {
    uint64_t act = last_low_ > last_byte_ ? last_low_ : last_byte_;
    if (!in_burst_ || now - act >= IDLE_US + 20000) {
      // Missed the level change (should not happen): start from the byte.
      begin(0);
      last_low_ = now;
      have_low_ = true;
    }
    if (byte_us_ == 0) byte_us_ = now;
    last_byte_ = now;
    n_bytes_++;
  }

  // A sentence with a good checksum completed. id is its first field
  // (e.g. "GNRMC"). For RMC pass the decoded second (or -1) and fix.
  // Returns true and fills *out when this sentence names the burst.
  bool on_sentence(const char *id, bool is_rmc, int64_t rmc_unix, bool rmc_fix,
                   int8_t sats, NmeaMark *out) {
    if (!in_burst_) return false;
    if (n_ids_ < MAX_IDS) {
      strncpy(ids_[n_ids_], id, 6);
      ids_[n_ids_][6] = 0;
      n_ids_++;
    }
    if (!is_rmc || named_) return false;
    named_ = true;
    out->gps_unix = (rmc_fix && rmc_unix > 0) ? rmc_unix : 0;
    out->start_us = start_us_;
    out->byte_us = byte_us_;
    out->fix = rmc_fix ? 1 : 0;
    out->sats = sats;
    return true;
  }

  // Shape of the last finished burst, for the O line.
  bool take_finished(uint32_t *bytes, uint32_t *dur_us, uint8_t *n_ids,
                     const char (**ids)[7]) {
    if (!have_done_) return false;
    have_done_ = false;
    *bytes = done_bytes_;
    *dur_us = done_dur_;
    *n_ids = done_n_ids_;
    *ids = done_ids_;
    return true;
  }

  uint32_t bursts() const { return bursts_; }

 private:
  bool have_low_ = false, in_burst_ = false, named_ = false;
  uint64_t last_low_ = 0, start_us_ = 0, byte_us_ = 0, last_byte_ = 0;
  uint32_t n_bytes_ = 0, bursts_ = 0;
  char ids_[MAX_IDS][7];
  uint8_t n_ids_ = 0;
  bool have_done_ = false;
  uint32_t done_bytes_ = 0, done_dur_ = 0;
  char done_ids_[MAX_IDS][7];
  uint8_t done_n_ids_ = 0;

  void begin(uint64_t now) {
    if (in_burst_) {
      done_bytes_ = n_bytes_;
      done_dur_ = (start_us_ && last_byte_ > start_us_)
                      ? (uint32_t)(last_byte_ - start_us_) : 0;
      done_n_ids_ = n_ids_;
      memcpy(done_ids_, ids_, sizeof ids_);
      have_done_ = true;
    }
    in_burst_ = true;
    named_ = false;
    start_us_ = now;
    byte_us_ = 0;
    n_bytes_ = 0;
    n_ids_ = 0;
    bursts_++;
  }
};
