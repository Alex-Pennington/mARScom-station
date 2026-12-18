// SPDX-License-Identifier: GPL-3.0-or-later
//
// The RSP2 stream's bookkeeping, apart from the SDRplay API so it runs off-air:
//
//   Rsp2Counter  — firstSampleNum (32 bits) to a 64-bit stream sample number, with
//                  sample loss sized from counter jumps.
//   SampleQueue  — the blocks between the stream callback and read(): real samples,
//                  and zero fill for lost ones, so a sample's index is its time.

#pragma once

#include "iq_source.h"

#include <algorithm>
#include <cstdint>
#include <deque>
#include <vector>

namespace gale {

// A cheap hash of a block's samples, for telling a re-delivered block from a new one.
// Never 0 (0 means "no hash").
inline uint64_t block_hash(const short* xi, const short* xq, unsigned n) {
    uint64_t h = 0x9e3779b97f4a7c15ull ^ n;
    for (unsigned i = 0; i < n; ++i) {
        const uint64_t v = (static_cast<uint64_t>(static_cast<uint16_t>(xi[i])) << 16) | static_cast<uint16_t>(xq[i]);
        h = (h ^ v) * 0x100000001b3ull;
        h ^= h >> 29;
    }
    return h | 1;
}

// What one callback block's counter says.
struct CounterStep {
    uint64_t num = 0;          // 64-bit stream number of the block's first sample
    uint32_t lost = 0;         // samples lost just before this block, to fill
    unsigned overlap = 0;      // leading samples of this block already passed on: drop them
    int lap = 0;               // the API counter read this many ring laps off (0: right)
    bool rebased = false;      // the count restarted here: the loss before it cannot be sized
    bool stale = false;        // the block re-delivers samples already passed on: not data
    const char* why = nullptr; // why it restarted, for the log
    uint32_t by = 0;           // the step, for the log
};

class Rsp2Counter {
public:
    // The API's ring: 3072 blocks. A counter off by whole laps of it is a misread.
    static constexpr int64_t LAP_BLOCKS = 3072;
    // How far from a whole lap a misread may sit: the rest is a small loss or overlap.
    static constexpr int64_t LAP_TOL = 16 * 1344;

    // max_fill: the largest loss filled; a larger forward jump restarts the count.
    explicit Rsp2Counter(uint32_t max_fill = 0xffffffffu) : max_fill_(max_fill) {}

    // One block of n samples whose API counter is fsn. reset: the API's reset flag.
    // count_loss: false while samples are dropped on purpose (a retune), so a jump is
    // not a loss. hash: block_hash of its samples (0: not checked).
    CounterStep feed(uint32_t fsn, unsigned n, bool reset, bool count_loss, uint64_t hash = 0) {
        CounterStep s;
        // A block whose counter and samples both match one already seen re-delivers
        // it: passed on as fill, never as data. On air (2026-11-22, 13.6 min burst):
        // 10436 such blocks against 332867 under a misread counter with new samples.
        if (hash && n) {
            Slot& sl = slots_[(fsn / n) % SLOTS];
            if (sl.hash && sl.fsn == fsn && sl.n == n) {
                if (sl.hash == hash) {
                    s.stale = true;
                    ++stale_;
                } else {
                    ++fresh_;
                }
            }
            if (!s.stale) sl = Slot{fsn, n, hash};
        }
        // Under load the API counter reads exactly one lap of its ring (3072 blocks,
        // 4128768 samples at 1344) ahead or behind, give or take a few hundred samples,
        // for one block or for half a minute, and then reads right again. The blocks
        // arrive on time: the counter is misread, the count is not broken. Taking a
        // step back as an offset to be undone by a matching forward step (the fix
        // before this) lost track when the steps came out of turn: it filled
        // 0.5 s losses that were not, and its 10 s rule dropped the counter epoch
        // through a 29 s misread that ended exactly where it began.
        // So a block is numbered from the counter less whole laps, the nearest reading
        // to where the stream is; what is left over is a real small loss or overlap.
        uint32_t c = fsn;
        int64_t left = 0;  // past a lap correction: + lost, - overlap
        bool lapped = false;
        if (have_fsn_ && !reset) {
            const int64_t d = static_cast<int32_t>(fsn - next_num_);
            const int64_t lap = LAP_BLOCKS * n;
            const int64_t m = d >= 0 ? (d + lap / 2) / lap : -((-d + lap / 2) / lap);
            const int64_t r = d - m * lap;
            // One lap only, as on air: a loss of whole laps is a loss, and big ones restart.
            if ((m == 1 || m == -1) && r <= LAP_TOL && r >= -LAP_TOL) {
                c = fsn - static_cast<uint32_t>(m * lap);
                s.lap = static_cast<int>(m);
                ++lapped_;
                left = r;
                lapped = true;
            }
        }
        // Otherwise loss comes from the API's own sample counter, never from arrival
        // times: a steady delivery-rate difference is not a loss and is never filled.
        // A jump is believed only when the next block continues from it; until then the
        // block is taken as contiguous.
        uint32_t jump = 0;
        if (reset || !have_next_) {
            glitch_ = false;
        } else if (lapped) {
            glitch_ = false;
            if (left > 0) jump = static_cast<uint32_t>(left);
        } else if (c != next_num_) {
            const int64_t d = static_cast<int32_t>(c - next_num_);
            if (d < 0 && -d <= LAP_TOL) {
                left = d;  // a small overlap: those samples are passed on already
                glitch_ = false;
            } else if (glitch_ && c == glitch_next_) {
                glitch_ = false;
                // Held. Forward: a loss. Back (not by laps): the counter restarted, and
                // unwrap sees it.
                if (static_cast<int32_t>(glitch_d_) > 0) jump = glitch_d_;
            } else {
                glitch_ = true;
                glitch_d_ = c - next_num_;
                glitch_next_ = c + n;
                ++glitches_;
                c = next_num_;
            }
        } else {
            glitch_ = false;
        }
        if (left < 0) s.overlap = static_cast<unsigned>(std::min<int64_t>(-left, n));
        s.num = unwrap(c, n, reset, s);
        if (jump && count_loss) {
            if (jump <= max_fill_) {
                s.lost = jump;
            } else if (!s.rebased) {
                // Too big to fill, and it may be a counter restart from above 2^31 that
                // reads as a forward jump: the count is not trusted past it.
                s.rebased = true;
                s.why = "jump too big to fill";
                s.by = jump;
            }
        }
        // The stream runs on from the furthest sample numbered.
        if (static_cast<int32_t>(c + n - next_num_) > 0 || !have_next_ || s.rebased) next_num_ = c + n;
        have_next_ = true;
        return s;
    }
    // A retune: the gap is deliberate, the next block is not checked for loss.
    void retune() { have_next_ = false; }

    uint64_t glitches() const { return glitches_; }  // jumps seen
    uint64_t lapped() const { return lapped_; }      // blocks numbered past a lap misread
    uint64_t fresh() const { return fresh_; }        // repeated counter, new samples
    uint64_t stale() const { return stale_; }        // repeated counter, same samples

private:
    // A counter restart (API reset, or a backward step that is neither a wrap nor a
    // small overlap) keeps the 64-bit count monotonic, continuing from the last end.
    uint64_t unwrap(uint32_t c, unsigned n, bool reset, CounterStep& s) {
        if (have_fsn_) {
            const uint32_t back_by = fsn_last_ - c;
            const bool before = c < fsn_last_;
            if (reset || (before && back_by <= 0x80000000u && back_by > LAP_TOL + n)) {
                base_ = end_num_ - c;
                s.rebased = true;
                s.why = reset ? "API reset" : "sample counter stepped back";
                s.by = reset ? 0 : back_by;
            } else if (before && back_by > 0x80000000u) {
                base_ += 1ull << 32;  // 32-bit wrap
            } else if (!before && c - fsn_last_ > 0x80000000u) {
                base_ -= 1ull << 32;  // a small overlap back across a wrap
            }
        }
        have_fsn_ = true;
        fsn_last_ = c;
        end_num_ = std::max(end_num_, base_ + c + n);
        return base_ + c;
    }

    // Recent blocks by API counter, a little over one ring lap.
    struct Slot {
        uint32_t fsn = 0;
        unsigned n = 0;
        uint64_t hash = 0;
    };
    static constexpr size_t SLOTS = 4096;
    std::vector<Slot> slots_ = std::vector<Slot>(SLOTS);

    uint32_t max_fill_;
    bool have_next_ = false, glitch_ = false, have_fsn_ = false;
    uint32_t next_num_ = 0, glitch_d_ = 0, glitch_next_ = 0, fsn_last_ = 0;
    uint64_t base_ = 0, end_num_ = 0, glitches_ = 0, lapped_ = 0, fresh_ = 0, stale_ = 0;
};

class SampleQueue {
public:
    void clear() {
        q_.clear();
        samples_ = 0;
        stored_ = 0;
    }
    size_t samples() const { return samples_; }  // queued, fill included
    size_t stored() const { return stored_; }    // real samples queued
    uint64_t filled() const { return filled_; }  // fill made so far
    uint64_t skipped() const { return skipped_; }

    // A run of n zeros for samples the radio lost; num is the first one's number.
    void push_fill(size_t n, uint64_t num) {
        Chunk z;
        z.zeros = n;
        z.num = num;
        samples_ += n;
        filled_ += n;
        q_.push_back(std::move(z));
    }
    // n real samples from xi/xq, the first numbered num.
    void push(const short* xi, const short* xq, unsigned n, uint64_t num) {
        Chunk c;
        c.num = num;
        c.iq.resize(static_cast<size_t>(n) * 2);
        for (unsigned i = 0; i < n; ++i) {
            c.iq[2 * i] = xi[i];
            c.iq[2 * i + 1] = xq[i];
        }
        samples_ += n;
        stored_ += n;
        q_.push_back(std::move(c));
    }

    // Bound the stored data at cap real samples. A reader that falls behind loses the
    // oldest real samples; they become fill of the same length, so time stays exact.
    // Real samples beyond the cap are dropped from the front into one leading fill
    // chunk, which also absorbs fill chunks behind it. O(1) per block: the callback must
    // never walk the queue (walking 36k chunks delayed it until the API delivered
    // blocks out of order).
    // Then bound the whole queue at cap_total, fill included: fill beyond it is skipped,
    // so a reader never falls further behind than that on zeros. Returns the samples
    // skipped; the stream is not contiguous where that is not 0.
    size_t bound(size_t cap, size_t cap_total) {
        while (stored_ > cap && !q_.empty()) {
            Chunk& f = q_.front();
            if (!f.zeros) {
                const size_t left = f.size() - f.used;
                f.iq.clear();
                f.iq.shrink_to_fit();
                f.num += f.used;  // the zeros start where the reader stopped
                f.zeros = left;
                f.used = 0;
                stored_ -= left;
                filled_ += left;
                continue;
            }
            if (q_.size() < 2) break;
            Chunk& nx = q_[1];
            const size_t left = nx.size() - nx.used;
            if (!nx.zeros) {
                stored_ -= left;
                filled_ += left;
            }
            f.zeros += left;
            q_.erase(q_.begin() + 1);
        }
        size_t skip = 0;
        if (samples_ > cap_total && !q_.empty() && q_.front().zeros) {
            Chunk& f = q_.front();
            skip = std::min(samples_ - cap_total, f.size() - f.used);
            f.used += skip;  // numbers stay exact: the next one read is f.num + f.used
            samples_ -= skip;
            skipped_ += skip;
            if (f.used == f.size()) q_.pop_front();
        }
        return skip;
    }

    // Up to n samples into b (iq, num, filled; unix_first from t0 + num / rate).
    // Returns how many.
    size_t read(IqBlock& b, size_t n, double t0, double rate) {
        b.iq.clear();
        b.iq.reserve(n * 2);
        b.unix_first = 0;
        b.filled = 0;
        size_t got = 0;
        while (got < n && !q_.empty()) {
            Chunk& c = q_.front();
            const size_t take = std::min(n - got, c.size() - c.used);
            if (got == 0) {
                b.num = c.num + c.used;
                b.unix_first = t0 + static_cast<double>(b.num) / rate;
            }
            if (c.zeros) {
                b.iq.insert(b.iq.end(), take * 2, 0);
                b.filled += take;
            } else {
                stored_ -= take;
                b.iq.insert(b.iq.end(), c.iq.begin() + 2 * c.used, c.iq.begin() + 2 * (c.used + take));
            }
            c.used += take;
            got += take;
            if (c.used == c.size()) q_.pop_front();
        }
        samples_ -= got;
        return got;
    }

private:
    // Real samples, or (zeros > 0) a run of fill with no data stored.
    struct Chunk {
        std::vector<int16_t> iq;
        size_t zeros = 0;  // fill samples
        uint64_t num = 0;  // stream sample number of the chunk's first sample
        size_t used = 0;   // samples already read
        size_t size() const { return zeros ? zeros : iq.size() / 2; }
    };
    std::deque<Chunk> q_;
    size_t samples_ = 0, stored_ = 0;
    uint64_t filled_ = 0, skipped_ = 0;
};

}  // namespace gale
