#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""sound_card_ppm: the station sound card's sample-rate error from nominal, in ppm. Keys nothing.

  python3 -I tools/sound_card_ppm.py [--private DIR] [--seconds 600] [--max-ppm N] [--own-sender]

The station's receive audio is already an RTP L16 stream: tools/rtp_send.py sends the local card
(Gangleri), draws-rtp sends the radio head's card (Har). Its RTP timestamp counts the card's own
samples (48 kHz nominal). This tool joins that stream as one more listener, for --seconds, and
reads each packet's kernel arrival time (SO_TIMESTAMPNS, the host's clock) against its timestamp.
The card's rate error is the slope of arrival time less timestamp/48000: the lower edge of the
arrival times (the smallest delay in each 10 s block) is fitted per unbroken run of the stream
(one sender, no marker bit, timestamps continuous with the sequence numbers), all runs sharing one
slope. Positive ppm: the card runs fast.

The reference is the host's clock, so the host clock must say it is synchronized (timedatectl
NTPSynchronized, read by rtp_send.time_source). The figure is the card against that clock.

Where the stream is named: gale-rx's own files, through gale_rx's own readers. audio-source in
gale-rx.conf (rtp:GROUP:PORT[:IFACE]), else the radio head's draws-rtp file (draws-rtp-env). Only
a multicast group is joined, with SO_REUSEADDR (live_110a.open_rtp), so gale-rx and live-110a keep
every packet. No sound card, serial port or PTT line is opened, and nothing is played. A card that
gale-rx records with arecord directly (no stream) is not measured: the card is busy, and this tool
never opens it.

--own-sender, under the engineering take-over only (tools/eng_takeover.py: the station's own sender,
gale-rtp-send-*, is stopped there, and held off): the session runs tools/rtp_send.py itself for the
window, from gale-rx's audio-card to the stream gale-rx.conf's audio-source names (TTL 0), and
stops it after. The figure is then the same measurement through the same sender: the card's
samples counted against the host clock's arrival times. It refuses outside a take-over (the card
is the station's then), and where the stream comes from the radio head (draws-rtp-env, Har: the
card is the Pi's, and its stream still runs).

Nothing is printed of the group, the port or any station value.
Exit: 0 measured (and inside --max-ppm when given); 1 measured and over --max-ppm, or the host clock
not synchronized, or too few clean blocks; 2 no stream to listen to, or bad arguments.
"""
import argparse
import json
import os
import select
import signal
import socket
import statistics
import struct
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

RATE = 48000
BLOCK_S = 10.0          # one lower-edge point per block
MIN_BLOCKS = 12         # fewer clean blocks than this is no measurement
MAX_SE_PPM = 2.0        # a fit with a larger standard error is no measurement
SECONDS = 600.0
SENDER_STOP_S = 5.0     # the own sender's SIGTERM, then this, then SIGKILL


class NoStream(Exception):
    """No RTP stream to listen to: the reason is the message."""


def rx_conf(private=None, env=None):
    """gale-rx's settings, through its own readers, the unit's Environment= winning."""
    import gale_rx
    conf = gale_rx.load_conf(gale_rx.private_dir(private))
    for k, v in (env or {}).items():
        if k in gale_rx.HOST_ENV and v is not None:
            conf[k] = v
    return conf


def stream_of(private=None, env=None):
    """(group, port, iface) of the station's receive stream, from gale-rx's files. Raises NoStream."""
    import gale_rx
    conf = rx_conf(private, env)
    src = conf.get("audio-source") or ""
    if not src:
        src = gale_rx.rtp_env_source(os.path.expanduser(conf.get("draws-rtp-env") or ""))
    if not src:
        raise NoStream("gale-rx records the card directly (no RTP stream): the card is busy and is not opened")
    m = gale_rx.AUDIO_SOURCE_RE.match(src)
    if not m:
        raise NoStream("the receive stream is not a multicast group: joining it would take its packets")
    return m.group(1), int(m.group(2)), m.group(3) or ""


def recv_stamped(sk):
    """(payload, arrival unix s) with the kernel's receive time when it is given, else the clock now."""
    import live_110a
    data, anc, _, _ = sk.recvmsg(2048, socket.CMSG_SPACE(16))
    for level, kind, b in anc:
        if level == socket.SOL_SOCKET and kind == live_110a.SO_TIMESTAMPNS and len(b) >= 16:
            sec, nsec = struct.unpack("=qq", b[:16])
            return data, sec + nsec / 1e9
    return data, time.time()


def listen(group, port, iface, seconds, clock=time.monotonic):
    """[(arrival, ssrc, seq, ts, marker, samples)] for every RTP packet heard in `seconds`."""
    import live_110a
    rtp, rtcp = live_110a.open_rtp(group, port, iface)
    rtcp.close()
    out = []
    end = clock() + seconds
    try:
        while clock() < end:
            r, _, _ = select.select([rtp], [], [], 0.5)
            if not r:
                continue
            while True:
                try:
                    pkt, t = recv_stamped(rtp)
                except BlockingIOError:
                    break
                u = live_110a.rtp_unpack(pkt)
                if u is None:
                    continue
                seq, ts, ssrc, payload = u
                out.append((t, ssrc, seq, ts, bool(pkt[1] & 0x80), len(payload) // 2))
    finally:
        rtp.close()
    return out


def runs(packets):
    """Split packets (arrival order) into unbroken runs: [[(arrival, ext_ts)]]. A run breaks at a new
    sender, a marker bit (the sender's overrun: its timestamp then jumps by a host-clock estimate), or
    a timestamp that does not follow the sequence numbers."""
    import live_110a
    out, cur, prev = [], [], None
    for t, ssrc, seq, ts, marker, n in sorted(packets, key=lambda p: p[0]):
        if prev is not None and ssrc == prev[0]:
            eseq = live_110a.unwrap(seq, prev[1], 16)
            ext = live_110a.unwrap(ts, prev[2], 32)
            dseq = eseq - prev[1]
            if dseq <= 0:
                continue  # duplicate or reordered: the earlier one is kept
            ok = not marker and ext - prev[2] == dseq * prev[3]
        else:
            eseq, ext, ok = seq, ts, False
        if not ok and cur:
            out.append(cur)
            cur = []
        cur.append((t, ext))
        prev = (ssrc, eseq, ext, n)
    if cur:
        out.append(cur)
    return out


def lower_edge(run, block_s=BLOCK_S):
    """[(t, y)]: per block of the run, the point with the smallest y = arrival - ext/RATE (the packet
    that waited least), so network and scheduling delay drop out. A block shorter than half is dropped."""
    if not run:
        return []
    t0, ext0 = run[0]
    best, count = {}, {}
    for t, ext in run:
        x = (ext - ext0) / RATE
        y = (t - t0) - x
        k = int(x // block_s)
        count[k] = count.get(k, 0) + 1
        if k not in best or y < best[k][1]:
            best[k] = (x, y)
    full = max(count.values())
    return [best[k] for k in sorted(best) if count[k] >= full / 2]


def fit(groups):
    """One slope over several runs, each with its own intercept: (slope, standard error, points).
    Points more than 4 MADs off the first fit are dropped and the fit is done again."""
    def once(gs):
        sxx = sxy = 0.0
        n = k = 0
        for g in gs:
            if len(g) < 2:
                continue
            mx = sum(x for x, _ in g) / len(g)
            my = sum(y for _, y in g) / len(g)
            sxx += sum((x - mx) ** 2 for x, _ in g)
            sxy += sum((x - mx) * (y - my) for x, y in g)
            n += len(g)
            k += 1
        if sxx <= 0 or n - k - 1 <= 0:
            return None
        b = sxy / sxx
        res = []
        for g in gs:
            if len(g) < 2:
                continue
            mx = sum(x for x, _ in g) / len(g)
            my = sum(y for _, y in g) / len(g)
            res.append([y - (my + b * (x - mx)) for x, y in g])
        ss = sum(r * r for rs in res for r in rs)
        se = (ss / (n - k - 1) / sxx) ** 0.5
        return b, se, n, res
    first = once(groups)
    if first is None:
        return None
    b, se, n, res = first
    flat = [abs(r) for rs in res for r in rs]
    lim = 4 * 1.4826 * (statistics.median(flat) or 1e-9) + 1e-6
    used = [g for g in groups if len(g) >= 2]
    kept = [[p for p, r in zip(g, rs) if abs(r) <= lim] for g, rs in zip(used, res)]
    second = once(kept)
    if second is None:
        return b, se, n
    return second[0], second[1], second[2]


def measure(packets, block_s=BLOCK_S):
    """{"ppm", "se_ppm", "blocks", "clean_blocks", "runs", "seconds"} from the packets, or {"why"} when there is
    no measurement. clean_blocks: the stream's clean blocks (the count held against MIN_BLOCKS); blocks: those the
    fit kept (the outliers dropped). A no-measurement result carries both, equal."""
    rs = [r for r in runs(packets) if len(r) >= 2]
    groups = [g for g in (lower_edge(r, block_s) for r in rs) if len(g) >= 2]
    span = sum((r[-1][1] - r[0][1]) / RATE for r in rs)
    nblocks = sum(len(g) for g in groups)
    if nblocks < MIN_BLOCKS:
        return {"why": f"{nblocks} clean {block_s:g} s blocks of the stream, fewer than {MIN_BLOCKS}",
                "blocks": nblocks, "clean_blocks": nblocks, "runs": len(rs), "seconds": round(span, 1)}
    f = fit(groups)
    if f is None:
        return {"why": "no fit", "blocks": nblocks, "clean_blocks": nblocks, "runs": len(rs),
                "seconds": round(span, 1)}
    slope, se, n = f
    # y = arrival - samples/RATE falls when the card counts samples faster than the host clock runs.
    return {"ppm": round(-slope * 1e6, 2), "se_ppm": round(se * 1e6, 2), "blocks": n, "clean_blocks": nblocks,
            "runs": len(rs), "seconds": round(span, 1)}


def own_card(private=None, env=None, session=None):
    """gale-rx's audio-card, for --own-sender: only inside the engineering take-over, and only where gale-rx.conf's
    audio-source names the stream (a sender on this host). Raises NoStream."""
    if session is None:
        import eng_takeover
        session = eng_takeover.session()
    if session is None or not session.marker_ok():
        raise NoStream("--own-sender runs only inside the engineering take-over: the card is the station's otherwise")
    conf = rx_conf(private, env)
    if not conf.get("audio-source"):
        raise NoStream("the stream is not sent from a card on this host (gale-rx.conf names no audio-source)")
    card = conf.get("audio-card") or ""
    if not card:
        raise NoStream("gale-rx.conf names no audio-card to send from")
    return card


def sender_argv(card, group, port, iface):
    """tools/rtp_send.py from the card to the stream, as the station's own sender sends it (TTL 0)."""
    return [sys.executable, "-I", os.path.join(HERE, "rtp_send.py"), "--card", card, "--group", group,
            "--port", str(port), "--ttl", "0", *(["--iface", iface] if iface else [])]


class OwnSender:
    """tools/rtp_send.py as this process's child for the measurement window. Its stderr (JSON lines that name the
    group and port) is read here and never printed; only an ALSA error's last words are kept."""

    def __init__(self, argv, popen=subprocess.Popen):
        self.argv, self.popen = argv, popen
        self.p = None
        self.error = ""
        self.xruns = 0
        self.reader = None

    def start(self):
        self.p = self.popen(self.argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                            text=True)
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()
        return self

    def _read(self):
        for line in self.p.stderr:
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if rec.get("event") == "rtp-send-start" and rec.get("ok") is False:
                self.error = str(rec.get("error") or "").rsplit(": ", 1)[-1][:120]
            elif rec.get("event") == "rtp-send-read-failed":
                self.error = f"the capture does not deliver (errno {rec.get('errno')})"
            elif rec.get("event") == "rtp-send-xrun":
                self.xruns = int(rec.get("xruns") or 0)

    def ended(self):
        """The sender's exit code when it ended by itself, else None."""
        return None if self.p is None else self.p.poll()

    def stop(self):
        if self.p is None:
            return
        if self.p.poll() is None:
            self.p.send_signal(signal.SIGTERM)
            try:
                self.p.wait(timeout=SENDER_STOP_S)
            except subprocess.TimeoutExpired:
                self.p.kill()
                self.p.wait()
        if self.reader is not None:
            self.reader.join(timeout=SENDER_STOP_S)
        if self.p.stderr is not None and not self.reader.is_alive():
            self.p.stderr.close()


def check(private=None, seconds=SECONDS, max_ppm=None, env=None, synced=None, hear=None, own_sender=False,
          sender=None, session=None):
    """The row: {"status": PASS|FAIL|NOT MEASURED, "why", ...}. own_sender: --own-sender (the take-over's).
    synced, hear, sender (an OwnSender-like class) and session are for the tests."""
    try:
        group, port, iface = stream_of(private, env)
        card = own_card(private, env, session) if own_sender else None
    except NoStream as e:
        return {"status": "NOT MEASURED", "why": str(e)}
    if synced is None:
        import rtp_send
        synced = rtp_send.time_source() == "NTP"
    if not synced:
        return {"status": "FAIL", "why": "the host clock does not say it is synchronized: no reference for the card"}
    snd = None
    if card is not None:
        try:
            snd = (sender or OwnSender)(sender_argv(card, group, port, iface)).start()
        except OSError as e:
            return {"status": "NOT MEASURED", "why": f"the own sender did not start: {e.strerror or e}"}
    try:
        packets = (hear or listen)(group, port, iface, seconds)
    except OSError as e:
        return {"status": "NOT MEASURED", "why": f"cannot join the receive stream: {e.strerror or e}"}
    finally:
        early = snd.ended() if snd is not None else None
        if snd is not None:
            snd.stop()
    if early is not None:
        why = f"the own sender ended during the window (exit {early})" + (f": {snd.error}" if snd.error else "")
        return {"status": "FAIL", "why": why, "sender": "own"}
    m = measure(packets)
    if snd is not None:
        m["sender"] = "own"
    if "ppm" not in m:
        return {**m, "status": "FAIL", "why": f"no measurement: {m['why']}"}
    if m["se_ppm"] > MAX_SE_PPM:
        return {**m, "status": "FAIL", "why": f"no measurement: standard error {m['se_ppm']} ppm over {MAX_SE_PPM:g}"}
    row = {**m, "status": "PASS", "why": f"{m['ppm']:+.2f} ppm +- {m['se_ppm']:.2f} against the host clock"}
    if max_ppm is not None:
        row["max_ppm"] = max_ppm
        if abs(m["ppm"]) > max_ppm:
            row.update(status="FAIL", why=f"{m['ppm']:+.2f} ppm, over {max_ppm:g}")
    return row


def unit_env(unit="gale-rx"):
    """gale-rx's unit Environment= (the settings that win over gale-rx.conf), read from systemd.
    The system unit first, then the user unit. Empty when neither answers."""
    import subprocess
    for scope in ([], ["--user"]):
        try:
            p = subprocess.run(["systemctl", *scope, "show", unit, "-p", "Environment", "--value"],
                               capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            continue
        env = {}
        for tok in p.stdout.split():
            k, sep, v = tok.partition("=")
            if sep:
                env[k] = v
        if env:
            import gale_rx
            return {key: env[e] for key, e in gale_rx.HOST_ENV.items() if e in env}
    return {}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--private", help="gale-rx's private directory (default: gale-rx's own)")
    ap.add_argument("--seconds", type=float, default=SECONDS)
    ap.add_argument("--max-ppm", type=float, default=None, help="fail when |ppm| is over this")
    ap.add_argument("--own-sender", action="store_true",
                    help="under the engineering take-over: send the card's stream here for the window")
    a = ap.parse_args(argv)
    if a.seconds < MIN_BLOCKS * BLOCK_S:
        ap.error(f"--seconds must be at least {MIN_BLOCKS * BLOCK_S:g}")
    row = check(a.private, a.seconds, a.max_ppm, env=unit_env(), own_sender=a.own_sender)
    print(f"sound card: {row['status']}: {row['why']}")
    return {"PASS": 0, "FAIL": 1}.get(row["status"], 2)


if __name__ == "__main__":
    sys.exit(main())
