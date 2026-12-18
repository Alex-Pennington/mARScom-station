// SPDX-License-Identifier: GPL-3.0-or-later
//
// ale-scan --wwv-defer-mins M: no WWV clock-sync block in the first M minutes of this run, so a scanner
// restarted for a new build scans ALE at once (Alex, 2026-12-01: "Skip WWV on --fresh restart"; ROADMAP 4.1
// rule 12, the record's (c)). After M minutes its blocks fall due as they would have: a block the plan's
// interval already made due waits until M minutes from the start, and the counter fix a new stream wants is
// first tried then. A block not yet due keeps its time. Nothing is kept for the next start.
//
// Pure: no ale-scan types, so tests/control_socket_test.cpp tests it alone.

#pragma once

namespace gale::wwv {

// At the start of a run (now, Unix seconds): move the last WWV time and the counter fix's next try so that no
// block falls due before now + defer_mins. every_min is the plan's WWV interval. defer_mins <= 0: nothing moves.
inline void defer_start(double now, double defer_mins, double every_min, double& last_wwv, double& count_retry_at) {
    if (defer_mins <= 0) return;
    const double until = now + defer_mins * 60;
    if (count_retry_at < until) count_retry_at = until;
    const double floor = until - every_min * 60;  // a block is due once now - last_wwv >= every_min * 60
    if (last_wwv < floor) last_wwv = floor;
}

}  // namespace gale::wwv
