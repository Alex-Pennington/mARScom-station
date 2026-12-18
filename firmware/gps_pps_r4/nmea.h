// SPDX-License-Identifier: GPL-3.0-or-later
// Minimal NMEA 0183 parser for the GPS PPS timer (RMC, GGA, ZDA).
//
// Plain C++ with no Arduino dependency, so the host tests can compile it.
// No heap, no stdio: feed() takes one byte at a time.
#pragma once
#include <stdint.h>

namespace nmea {

// Days since 1970-01-01 for a proleptic Gregorian date.
// Algorithm: H. Hinnant, "chrono-Compatible Low-Level Date Algorithms"
// (days_from_civil), published into the public domain.
inline int64_t days_from_civil(int64_t y, unsigned m, unsigned d) {
  y -= m <= 2;
  const int64_t era = (y >= 0 ? y : y - 399) / 400;
  const unsigned yoe = (unsigned)(y - era * 400);
  const unsigned doy = (153 * (m + (m > 2 ? -3 : 9)) + 2) / 5 + d - 1;
  const unsigned doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
  return era * 146097 + (int64_t)doe - 719468;
}

enum Kind : uint8_t { NONE = 0, RMC = 1, GGA = 2, ZDA = 3, OTHER = 4, BAD = 5 };

struct Fix {
  // Time of day from the sentence. time_ok is false when the field is empty.
  bool time_ok = false;
  uint8_t hh = 0, mm = 0, ss = 0;
  uint16_t ms = 0;  // fractional part of the second, in ms
  // Date (RMC, ZDA). date_ok is false when empty.
  bool date_ok = false;
  uint16_t year = 0;
  uint8_t month = 0, day = 0;
  // RMC status A = valid fix. GGA quality > 0 = fix.
  bool valid = false;
  int8_t sats = -1;  // GGA only, -1 when absent
};

// Unix seconds for a fix with date and time, or -1.
inline int64_t unix_seconds(const Fix &f) {
  if (!f.time_ok || !f.date_ok) return -1;
  if (f.month < 1 || f.month > 12 || f.day < 1 || f.day > 31) return -1;
  if (f.hh > 23 || f.mm > 59 || f.ss > 60) return -1;
  return days_from_civil(f.year, f.month, f.day) * 86400 + f.hh * 3600 +
         f.mm * 60 + f.ss;
}

class Parser {
 public:
  // Feed one byte. Returns the kind of sentence completed by this byte,
  // or NONE. On RMC/GGA/ZDA the decoded fields are in last().
  Kind feed(char c) {
    if (c == '$') {
      len_ = 0;
      in_ = true;
      star_ = -1;
      return NONE;
    }
    if (!in_) return NONE;
    if (c == '\r' || c == '\n') {
      in_ = false;
      return finish();
    }
    if (len_ >= sizeof(buf_) - 1) {  // too long: drop it
      in_ = false;
      bad_++;
      return BAD;
    }
    if (c == '*') star_ = len_;
    buf_[len_++] = c;
    return NONE;
  }

  const Fix &last() const { return fix_; }
  // First field of the last sentence with a good checksum, e.g. "GNRMC".
  const char *last_id() const { return id_; }
  uint32_t bad_count() const { return bad_; }

 private:
  char buf_[96];
  uint8_t len_ = 0;
  int star_ = -1;
  bool in_ = false;
  uint32_t bad_ = 0;
  Fix fix_;
  char id_[7] = {0};

  static int hexval(char c) {
    if (c >= '0' && c <= '9') return c - '0';
    if (c >= 'A' && c <= 'F') return c - 'A' + 10;
    if (c >= 'a' && c <= 'f') return c - 'a' + 10;
    return -1;
  }

  static bool digits(const char *s, int n, int *out) {
    int v = 0;
    for (int i = 0; i < n; i++) {
      if (s[i] < '0' || s[i] > '9') return false;
      v = v * 10 + (s[i] - '0');
    }
    *out = v;
    return true;
  }

  // hhmmss[.sss]
  static bool parse_time(const char *s, Fix *f) {
    int hh, mm, ss;
    if (!digits(s, 2, &hh) || !digits(s + 2, 2, &mm) || !digits(s + 4, 2, &ss))
      return false;
    int ms = 0;
    if (s[6] == '.') {
      int scale = 100;
      for (const char *p = s + 7; *p >= '0' && *p <= '9'; p++) {
        ms += (*p - '0') * scale;
        scale /= 10;
      }
    } else if (s[6] != 0) {
      return false;
    }
    f->hh = (uint8_t)hh;
    f->mm = (uint8_t)mm;
    f->ss = (uint8_t)ss;
    f->ms = (uint16_t)ms;
    f->time_ok = true;
    return true;
  }

  static int field_len(const char *s) {
    int n = 0;
    while (s[n]) n++;
    return n;
  }

  Kind finish() {
    if (star_ < 0 || len_ != star_ + 3) {
      bad_++;
      return BAD;
    }
    uint8_t sum = 0;
    for (int i = 0; i < star_; i++) sum ^= (uint8_t)buf_[i];
    int h = hexval(buf_[star_ + 1]), l = hexval(buf_[star_ + 2]);
    if (h < 0 || l < 0 || sum != (uint8_t)(h * 16 + l)) {
      bad_++;
      return BAD;
    }
    buf_[star_] = 0;
    // Split on commas, in place.
    const char *field[24];
    int nf = 0;
    field[nf++] = buf_;
    for (int i = 0; i < star_ && nf < 24; i++) {
      if (buf_[i] == ',') {
        buf_[i] = 0;
        field[nf++] = buf_ + i + 1;
      }
    }
    const char *id = field[0];
    {
      int i = 0;
      for (; i < 6 && id[i]; i++) id_[i] = id[i];
      id_[i] = 0;
    }
    if (field_len(id) != 5) return OTHER;
    const char *type = id + 2;  // skip talker (GP, GN, GL, GA, BD ...)
    Fix f;
    if (type[0] == 'R' && type[1] == 'M' && type[2] == 'C') {
      if (nf < 10) { bad_++; return BAD; }
      if (field[1][0] && !parse_time(field[1], &f)) { bad_++; return BAD; }
      f.valid = field[2][0] == 'A';
      int dd, mo, yy;
      if (field_len(field[9]) == 6 && digits(field[9], 2, &dd) &&
          digits(field[9] + 2, 2, &mo) && digits(field[9] + 4, 2, &yy)) {
        f.day = (uint8_t)dd;
        f.month = (uint8_t)mo;
        f.year = (uint16_t)(2000 + yy);
        f.date_ok = true;
      }
      fix_ = f;
      return RMC;
    }
    if (type[0] == 'G' && type[1] == 'G' && type[2] == 'A') {
      if (nf < 8) { bad_++; return BAD; }
      if (field[1][0] && !parse_time(field[1], &f)) { bad_++; return BAD; }
      int q = 0, n = -1;
      if (field[6][0]) digits(field[6], field_len(field[6]), &q);
      if (field[7][0] && field_len(field[7]) <= 2) digits(field[7], field_len(field[7]), &n);
      f.valid = q > 0;
      f.sats = (int8_t)n;
      fix_ = f;
      return GGA;
    }
    if (type[0] == 'Z' && type[1] == 'D' && type[2] == 'A') {
      if (nf < 5) { bad_++; return BAD; }
      if (field[1][0] && !parse_time(field[1], &f)) { bad_++; return BAD; }
      int dd, mo, yyyy;
      if (field_len(field[2]) == 2 && digits(field[2], 2, &dd) &&
          field_len(field[3]) == 2 && digits(field[3], 2, &mo) &&
          field_len(field[4]) == 4 && digits(field[4], 4, &yyyy)) {
        f.day = (uint8_t)dd;
        f.month = (uint8_t)mo;
        f.year = (uint16_t)yyyy;
        f.date_ok = true;
      }
      // ZDA carries no fix flag; the caller takes validity from RMC/GGA.
      fix_ = f;
      return ZDA;
    }
    return OTHER;
  }
};

}  // namespace nmea
