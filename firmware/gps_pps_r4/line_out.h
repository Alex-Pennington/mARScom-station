// SPDX-License-Identifier: GPL-3.0-or-later
// Fixed-size text line builder: no heap, no printf.
#pragma once
#include <stdint.h>

struct Line {
  char buf[128];
  uint8_t n = 0;
  void ch(char c) { if (n < sizeof(buf) - 1) buf[n++] = c; }
  void str(const char *s) { while (*s) ch(*s++); }
  void u64(uint64_t v) {
    char t[21];
    int i = 0;
    do { t[i++] = (char)('0' + v % 10); v /= 10; } while (v);
    while (i) ch(t[--i]);
  }
  void i64(int64_t v) {
    if (v < 0) { ch('-'); u64((uint64_t)(-v)); } else u64((uint64_t)v);
  }
  void sp() { ch(' '); }
};
