// SPDX-License-Identifier: GPL-3.0-or-later
// GPS PPS timer for the Arduino UNO R4 Minima (Renesas RA4M1).
//
// Wiring (through a 5 V level shifter, see docs/gps-pps.md):
//   GPS TX  -> D0 (Serial1 RX, P301), NMEA at 9600 baud
//   GPS PPS -> D2 (P105 = GTIOC1A), rising edge captured by timer GPT1
//   D1 (Serial1 TX, P302) is left as a high-impedance input: this firmware
//   never drives it, because a 5 V high would exceed the u-blox RX pin's
//   3.6 V absolute maximum if GPS RX is wired straight to D1.
//
// The local clock is GPT1, a 32-bit counter on PCLKD (48 MHz from the
// on-chip HOCO, nominal), extended to 64 bits in software. The PPS edge is
// latched by GPT1 input capture A in hardware, so loop timing does not touch
// the edge time. Times sent to the host are that counter in microseconds
// (ticks / 48). The HOCO is only +-1 % accurate (RA4M1 datasheet Table 2.22),
// so the host fits the real rate; PPS periods show it too.
//
// USB serial protocol, one line each, '\n' terminated:
//   host -> device  T <id>        time-transfer request, id = 1..18 digits
//   device -> host  R <id> <rx_us> <tx_us>
//   host -> device  V             version request
//   device -> host  I gps_pps_r4 <version> tick_hz=48000000
//   device -> host  P <gps_unix> <edge_us> <fix> <sats> <period_us>   each PPS edge
//   device -> host  S <now_us> <fix> <sats> <nmea_age_ms> <pps_count> <glitches> <nmea_bad> <dropped> <pin_rises> <pin_high_pct> <loop_max_us>
//                   once a second, GPS or not. pin_rises and pin_high_pct
//                   come from polling the D2 pin level in software over the
//                   last second: a wiring check that does not depend on the
//                   timer capture. loop_max_us is the longest gap between
//                   two polls of the RX pin in that second.
//   device -> host  N <gps_unix> <start_us> <byte_us> <fix> <sats>   each NMEA burst
//                   start_us: first low level seen on D0 after a 100 ms quiet
//                   gap (the burst's first start bit, late by up to
//                   loop_max_us). byte_us: that first byte in the UART buffer,
//                   about one character (1.04 ms at 9600 baud) later.
//                   gps_unix: the second named by the burst's RMC; 0 if the
//                   RMC has no fix or is missing.
//   device -> host  O <bytes> <dur_us> <sentence ids...>   shape of one burst
//                   in 60: byte count, first start bit to last byte, order
// Any other input line is ignored (ModemManager may probe the port).
// No dynamic allocation, no blocking: a line that does not fit in the USB
// buffer is dropped and counted.

#include <Arduino.h>
#include "nmea.h"
#include "pps_core.h"
#include "line_out.h"
#include "burst.h"

static const char VERSION[] = "3";
static const uint32_t TICKS_PER_US = 48;  // PCLKD = HOCO 48 MHz, divider 1

// ---- 64-bit local clock from GPT1 -----------------------------------------

static uint32_t g_last32 = 0;
static uint64_t g_high = 0;

// Must run at least once per 2^32 ticks (89 s); loop() runs it constantly.
static inline uint64_t now_ticks() {
  uint32_t c = R_GPT1->GTCNT;
  if (c < g_last32) g_high += (1ULL << 32);
  g_last32 = c;
  return g_high + c;
}

static inline uint64_t now_us() { return now_ticks() / TICKS_PER_US; }

static void gpt1_start() {
  R_BSP_MODULE_START(FSP_IP_GPT, 1);
  R_GPT1->GTWP = 0xA500;             // write key, protection off
  R_GPT1->GTCR = 0;                  // stopped, saw-wave, PCLKD/1
  R_GPT1->GTUDDTYC = 0x00000001;     // count up
  R_GPT1->GTPR = 0xFFFFFFFFu;
  R_GPT1->GTPBR = 0xFFFFFFFFu;
  R_GPT1->GTCNT = 0;
  R_GPT1->GTBER = 0;                 // no buffering of GTCCRA
  // GTIOR: GTIOCA as input (OAE = 0), noise filter A on, PCLKD/1 sampling.
  R_GPT1->GTIOR = (1u << 13);
  // Capture A on a GTIOCA rising edge, whatever GTIOCB is (ASCARBL|ASCARBH).
  R_GPT1->GTICASR = (1u << 8) | (1u << 9);
  R_GPT1->GTST = 0;
  // D2 = P105 to the GPT peripheral function (GTIOC1A).
  R_IOPORT_PinCfg(&g_ioport_ctrl, BSP_IO_PORT_01_PIN_05,
                  (uint32_t)(IOPORT_CFG_PERIPHERAL_PIN | IOPORT_PERIPHERAL_GPT1));
  g_last32 = 0;
  g_high = 0;
  R_GPT1->GTCR_b.CST = 1;            // start counting
}

// Returns true with the 64-bit tick time of a captured rising edge.
static bool take_capture(uint64_t *ticks) {
  if (!R_GPT1->GTST_b.TCFA) return false;
  uint32_t cap = R_GPT1->GTCCR[0];   // GTCCRA
  R_GPT1->GTST_b.TCFA = 0;
  uint64_t now = now_ticks();
  uint32_t age = (uint32_t)now - cap;  // modulo 2^32, edge is < 89 s old
  *ticks = now - age;
  return true;
}

// ---- output ------------------------------------------------------------------

static uint32_t g_dropped = 0;


static void send(Line &l) {
  l.ch('\n');
  // Never block: if the host is not reading, drop the line.
  if (Serial.availableForWrite() < (int)l.n) {
    g_dropped++;
    return;
  }
  Serial.write((const uint8_t *)l.buf, l.n);
}

static void send_pps(const PpsLine &p) {
  Line l;
  l.ch('P'); l.sp();
  l.i64(p.gps_unix); l.sp();
  l.u64(p.edge_us); l.sp();
  l.u64(p.fix); l.sp();
  l.i64(p.sats); l.sp();
  l.u64(p.period_us);
  send(l);
}

// ---- host commands -----------------------------------------------------------

static char g_cmd[32];
static uint8_t g_cmd_n = 0;
static bool g_cmd_overflow = false;
static uint64_t g_cmd_rx_ticks = 0;

static void handle_cmd(const char *s, uint8_t n, uint64_t rx_ticks) {
  if (n == 1 && s[0] == 'V') {
    Line l;
    l.str("I gps_pps_r4 "); l.str(VERSION); l.str(" tick_hz=48000000");
    send(l);
    return;
  }
  if (n < 3 || s[0] != 'T' || s[1] != ' ') return;
  if (n - 2 > 18) return;
  for (uint8_t i = 2; i < n; i++)
    if (s[i] < '0' || s[i] > '9') return;
  Line l;
  l.ch('R'); l.sp();
  for (uint8_t i = 2; i < n; i++) l.ch(s[i]);
  l.sp();
  l.u64(rx_ticks / TICKS_PER_US); l.sp();
  l.u64(now_us());                    // tx stamp, taken as late as possible
  send(l);
}

static void poll_usb() {
  int avail = Serial.available();
  while (avail-- > 0) {
    int c = Serial.read();
    if (c < 0) break;
    if (g_cmd_n == 0 && !g_cmd_overflow) g_cmd_rx_ticks = now_ticks();
    if (c == '\n' || c == '\r') {
      if (!g_cmd_overflow && g_cmd_n) handle_cmd(g_cmd, g_cmd_n, g_cmd_rx_ticks);
      g_cmd_n = 0;
      g_cmd_overflow = false;
      continue;
    }
    if (g_cmd_n < sizeof(g_cmd)) g_cmd[g_cmd_n++] = (char)c;
    else g_cmd_overflow = true;
  }
}

// ---- main --------------------------------------------------------------------

// Software view of the D2 level, for the wiring check in the S line.
static bool g_pin_last = false;
static uint32_t g_pin_rises = 0, g_pin_high = 0, g_pin_samples = 0;

static inline void sample_pin() {
  bool high = (R_PORT1->PIDR & (1u << 5)) != 0;  // P105 = D2
  if (high && !g_pin_last) g_pin_rises++;
  g_pin_last = high;
  g_pin_samples++;
  if (high) g_pin_high++;
}

// RX pin (D0 = P301) level, polled for the NMEA burst-start mark.
static uint64_t g_last_poll_us = 0;
static uint32_t g_loop_max_us = 0;

static inline void poll_rx_level(BurstTracker &b) {
  uint64_t now = now_us();
  if (g_last_poll_us && now - g_last_poll_us > g_loop_max_us)
    g_loop_max_us = (uint32_t)(now - g_last_poll_us);
  g_last_poll_us = now;
  bool low = (R_PORT3->PIDR & (1u << 1)) == 0;   // UART idle is high
  b.on_level(now, low);
}

static nmea::Parser g_nmea;
static PpsCore g_pps;
static BurstTracker g_burst;
static uint64_t g_next_status_us = 0;

static void send_mark(const NmeaMark &m) {
  Line l;
  l.ch('N'); l.sp();
  l.i64(m.gps_unix); l.sp();
  l.u64(m.start_us); l.sp();
  l.u64(m.byte_us); l.sp();
  l.u64(m.fix); l.sp();
  l.i64(m.sats);
  send(l);
}

static void send_burst_shape() {
  uint32_t bytes, dur;
  uint8_t n;
  const char (*ids)[7];
  if (!g_burst.take_finished(&bytes, &dur, &n, &ids)) return;
  // One in 60 bursts (and the first), to keep USB traffic down.
  if (g_burst.bursts() % 60 != 2) return;
  Line l;
  l.ch('O'); l.sp();
  l.u64(bytes); l.sp();
  l.u64(dur);
  for (uint8_t i = 0; i < n; i++) { l.sp(); l.str(ids[i]); }
  send(l);
}

void setup() {
  Serial.begin(115200);   // USB CDC; the rate is ignored
  Serial1.begin(9600);    // u-blox default UART rate
  // Release D1 (TX) so it is never driven to 5 V; see the header comment.
  R_IOPORT_PinCfg(&g_ioport_ctrl, BSP_IO_PORT_03_PIN_02,
                  (uint32_t)IOPORT_CFG_PORT_DIRECTION_INPUT);
  gpt1_start();
  g_next_status_us = now_us() + 1000000;
}

void loop() {
  PpsLine p;
  NmeaMark m;
  uint64_t t;

  poll_rx_level(g_burst);

  if (take_capture(&t)) {
    if (g_pps.on_edge(t / TICKS_PER_US, &p)) send_pps(p);
  }

  // NMEA from the GPS. Bounded per pass so USB stays responsive.
  for (int i = 0; i < 16 && Serial1.available() > 0; i++) {
    int c = Serial1.read();
    if (c < 0) break;
    uint64_t tb = now_us();
    g_burst.on_byte(tb);
    nmea::Kind k = g_nmea.feed((char)c);
    if (k == nmea::NONE || k == nmea::BAD) continue;
    const nmea::Fix &f = g_nmea.last();
    if (k == nmea::RMC || k == nmea::GGA || k == nmea::ZDA) {
      if (g_pps.on_nmea(k, f, tb, &p)) send_pps(p);
    }
    int64_t sec = -1;
    if (k == nmea::RMC && f.time_ok && f.ms == 0) sec = nmea::unix_seconds(f);
    if (g_burst.on_sentence(g_nmea.last_id(), k == nmea::RMC, sec,
                            k == nmea::RMC && f.valid, g_pps.sats(), &m))
      send_mark(m);
    poll_rx_level(g_burst);
  }

  poll_rx_level(g_burst);
  poll_usb();
  poll_rx_level(g_burst);
  sample_pin();
  send_burst_shape();

  uint64_t now = now_us();
  if (g_pps.poll(now, &p)) send_pps(p);

  if (now >= g_next_status_us) {
    g_next_status_us += 1000000;
    if (now >= g_next_status_us) g_next_status_us = now + 1000000;
    Line l;
    l.ch('S'); l.sp();
    l.u64(now); l.sp();
    l.u64(g_pps.fix() ? 1 : 0); l.sp();
    l.i64(g_pps.sats()); l.sp();
    l.i64(g_pps.nmea_age_ms(now)); l.sp();
    l.u64(g_pps.count()); l.sp();
    l.u64(g_pps.glitches()); l.sp();
    l.u64(g_nmea.bad_count()); l.sp();
    l.u64(g_dropped); l.sp();
    l.u64(g_pin_rises); l.sp();
    l.u64(g_pin_samples ? (uint64_t)g_pin_high * 100 / g_pin_samples : 0); l.sp();
    l.u64(g_loop_max_us);
    send(l);
    g_pin_rises = g_pin_high = g_pin_samples = 0;
    g_loop_max_us = 0;
  }
}
