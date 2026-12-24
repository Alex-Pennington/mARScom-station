#!/usr/bin/env python3 -I
# SPDX-License-Identifier: GPL-3.0-or-later
"""T6 video: from one recorded run (tools/t6_record.sh) to one side-by-side MP4 with a transcript.

    t6_video.py stamp                 stdin to stdout, each line stamped with this host's clock (the record script's)
    t6_video.py audio RUN OUTDIR      OUTDIR/audio-<station>.wav from the taps' RTP records, on the run's clock
    t6_video.py align RUN OUTDIR      the stations' clock error from the run's own data (reported, not applied)
    t6_video.py subs RUN OUTDIR       OUTDIR/t6-transcript.vtt, video.ass and t6-capture-notices.jsonl
    t6_video.py build RUN OUTDIR [LEG.log]   audio, pictures, transcript, then the MP4

The picture. Gangleri is always on the left and Har on the right, both at one panel height. Each station's pictures are
the frames the recorder took (frames-tap.mjs) with these changes: a picture is shown only when its screen is new or its
content really changed (CHANGE_PX, the title bar's clock left out), and held until the next such change; and where the
walk bounces a kiosk between two screens while it polls for a change (the title bar's screen name alternates X Y X Y, at least four runs),
only the watched screen's frames count: the screen whose content changes, else the one the walk settles on. A picture held
for GAP_S or longer is marked on its panel's header band, with its age (held_marks).

The transcript. Under both panels, the stage as a heading in plain words (STAGE_PLAIN, from the menu's own section header in
leg.log) and the last lines either station reported: ALE call states with MIL-STD-188-141B's stage names and message states.
When no picture was captured from a kiosk, with the reason, and when pictures came again, is not in the transcript: it goes to
t6-capture-notices.jsonl (capture_notices). The gaps are read from the recorder's own record, frames/capture-events.jsonl
(tools/capture_events.py). Only a run recorded before there was one has its gaps inferred from the missing frames. Every time is on the host that ran the recorder: a station's own
clock minus the offset t6_record.sh measured over ssh (the mean of the offsets before and after the run). A state a station
never reported is not shown.
"""
import bisect
import json
import os
import re
import struct
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import capture_events  # noqa: E402

STATIONS = ('gangleri', 'har')
RATE = 48000
FPS = 5            # output frame rate; a picture changes on the nearest 0.2 s, held until the next real change
# One canvas: both kiosks at one panel height (their own widths: 1280x1024 and 1920x1080), side by side with a gap,
# a header line over them, and the transcript strip under both.
PANEL_H, HEAD_H, BAND_H, PANEL_GAP = 790, 60, 300, 0
PANEL_G_W, PANEL_H_W = 988, 1404
CANVAS_W, CANVAS_H = PANEL_G_W + PANEL_GAP + PANEL_H_W, HEAD_H + PANEL_H + BAND_H
# What each kiosk's display size is. A frame's station is the tag the recorder gave it at capture (the walk's own socket
# name); the size is only a check on it, reported and never used to move a frame to the other panel.
DISPLAY = {(1280, 1024): 'gangleri', (1920, 1080): 'har'}
BURST_S = 0.05     # leg.log lines stamped this close are one burst of the menu's output
GAP_S = 10.0       # a kiosk with no new picture for this long is marked on its panel
HOLD_S = 8.0       # how long a reported state stays on screen
FONT = 'DejaVu Sans'
MONO = 'DejaVu Sans Mono'   # the transcript strip: station tags line up
NOTICES = 't6-capture-notices.jsonl'


def stamp():
    for line in sys.stdin:
        sys.stdout.write(f'{time.time():.3f} {line}')
        sys.stdout.flush()


# ---- the run ------------------------------------------------------------------------------------------------

def load_meta(run):
    m = json.load(open(os.path.join(run, 'meta.json')))
    off = {}
    for st in STATIONS:
        xs = [m[k][st]['offset_s'] for k in ('clock_before', 'clock_after') if st in m.get(k, {})]
        off[st] = sum(xs) / len(xs) if xs else 0.0
    m['offset'] = off
    return m


# ---- audio --------------------------------------------------------------------------------------------------

def read_rtp(path):
    """[(wall, ts, seq, payload)] from rtp_tap.py's records."""
    out = []
    data = open(path, 'rb').read()
    i, n = 0, len(data)
    while i + 16 <= n:
        wall, ts, seq, ln = struct.unpack('>dIHH', data[i:i + 16])
        if i + 16 + ln > n:
            break
        out.append((wall, ts, seq, data[i + 16:i + 16 + ln]))
        i += 16 + ln
    return out


def build_wav(run, st, meta, seconds, out=None):
    """RUN/audio-<st>.wav: the receive audio on the run's clock, silence where the stream had none."""
    import numpy as np
    pk = read_rtp(os.path.join(run, f'audio-{st}.rtp'))
    total = int(seconds * RATE)
    buf = np.zeros(total, dtype=np.int16)
    off, start = meta['offset'][st], meta['start']
    # segments: a timestamp step the sequence numbers do not explain starts a new one (a stream restart)
    segs, cur, prev = [], [], None
    seen = set()
    for wall, ts, seq, pay in pk:
        if (seq, ts) in seen:
            continue
        seen.add((seq, ts))
        if prev is not None:
            dseq = (seq - prev[2]) & 0xFFFF
            dts = (ts - prev[1]) & 0xFFFFFFFF
            if dseq > 2000 or abs(dts - dseq * (len(prev[3]) // 2)) > 2 * RATE // 100:
                segs.append(cur)
                cur = []
        cur.append((wall, ts, pay))
        prev = (wall, ts, seq, pay)
    if cur:
        segs.append(cur)
    placed = 0
    for seg in segs:
        if len(seg) < 5:
            continue
        ts0 = seg[0][1]
        rel = [((ts - ts0) & 0xFFFFFFFF) / RATE for _, ts, _ in seg]
        anchors = sorted((wall - off - start) - r for (wall, _, _), r in zip(seg, rel))
        base = anchors[len(anchors) // 20]       # the 5th percentile: the least delayed packets
        for (wall, ts, pay), r in zip(seg, rel):
            a = np.frombuffer(pay[:len(pay) // 2 * 2], dtype='>i2')
            p = int(round((base + r) * RATE))
            if p < 0 or p + len(a) > total:
                continue
            buf[p:p + len(a)] = a
            placed += len(a)
    path = os.path.join(out or run, f'audio-{st}.wav')
    with open(path, 'wb') as f:
        f.write(b'RIFF' + struct.pack('<I', 36 + buf.nbytes) + b'WAVEfmt ' + struct.pack('<IHHIIHH', 16, 1, 1, RATE, RATE * 2, 2, 16)
                + b'data' + struct.pack('<I', buf.nbytes) + buf.tobytes())
    return path, placed / RATE


# ---- subtitles ------------------------------------------------------------------------------------------------

# The menu's own step names (scripts/test-menu.sh, "== step NAME") with the menu's words for them.
STEP_WORDS = {
    'fresh-gangleri': '--fresh: station software deployed, then the pre-key T2 check (Gangleri)',
    'fresh-har': '--fresh: station software deployed, then the pre-key T2 check (Har)',
    'scan-cleanup': 'scan cleanup',
    't2-both': 'T2 on both stations',
    'frontend': 'front end ready on both kiosks',
    't3': 'T3: the round trip, both ways, from the kiosks',
    'ale': 'ALE leg',
    'collective': 'ALE leg, collective call',
    'standing': 'station-runs-itself step (stage 5)',
    'emcon': 'EMCON step (stage 5)',
    'rlsu': 'RLSU step (stage 6)',
    'voice': 'station voice step',
    'follow-on': 'follow-on step',
    'scan-services': 'scan of the services',
    'word-label': 'word label step',
    'lqa-service': 'LQA service step',
    'payload-modes': 'payload modes step',
    'tx-read': 'transmit read step',
    'key-order': 'key order step',
    'air-steps': 'air steps',
    'lqa-poll': 'LQA poll step',
    'prekey': 'both stations checked before any setup (read only)',
}
ALE_WORDS = {
    'calling': 'ALE: calling (the call, MIL-STD-188-141B A.5.5.3.1)',
    'waiting': 'ALE: waiting for the response (A.5.5.3.3)',
    'linked': 'ALE: linked (call, response and acknowledgment done, A.5.5.3.4)',
    'ended': 'ALE: link ended (termination, A.5.5.3.5)',
    'failed': 'ALE: call failed',
    'polled': 'ALE: LQA poll done',
    'moving': 'ALE: moving to another channel',
    'refused': 'ALE: call refused (TWAS in the response, A.5.5.3.3)',
}
OUT_WORDS = {
    'queued': 'message queued to send', 'sending': 'message sending', 'written': 'burst written, waiting for the key',
    'sent': 'message sent on the air', 'acked': 'frame ACK received (the link\'s own answer)', 'failed': 'send failed',
    'unacked': 'no ACK yet, goes again when heard', 'held': 'message held', 'cancelled': 'message cancelled',
    'expired': 'message expired', 'delivered': 'message delivered',
}
IN_WORDS = {'received': 'message received', 'overheard': 'traffic for another station heard', 'garbled': 'garbled copy heard'}


def parse_leg(run, meta, log=None):
    """[(rel_s, 'stage', station-or-None, text)] from leg.log's stamped lines.

    A stamp is the time the menu PRINTED a line, and most legs print their whole report, header included, only when
    they end (the payload-modes leg, Stage 5, EMCON, Stage 6 and Stage 7 are each one instant). Legs run one after
    another with nothing between them, so a leg began when the output before its header stopped: such a header's time
    here is the stamp of the last line printed before the header's burst (lines within BURST_S of each other are one
    burst). A header the menu echoed at the leg's start (T2, T3, --fresh) takes its own stamp: it is one whose next
    line is not in its burst, where a report printed at the end has its header and body in one burst."""
    ev = []
    last = before = None
    with open(log or os.path.join(run, 'leg.log'), errors='replace') as f:
        rows = [(float(m.group(1)), m.group(2)) for m in (re.match(r'(\d+\.\d+) (.*)', x.rstrip('\n')) for x in f) if m]
    for i, (stamp, text) in enumerate(rows):
        if last is None or stamp - last > BURST_S:
            before = last      # the last line printed before this burst: where the previous leg stopped
        last = stamp
        echoed = i + 1 < len(rows) and rows[i + 1][0] - stamp > BURST_S
        t = (stamp if echoed or before is None else before) - meta['start']
        s = re.match(r'== step (\S+)', text)
        if s:
            name = s.group(1)
            ev.append((t, 'stage', None, STEP_WORDS.get(name, name)))
            continue
        h = re.match(r'== (.*)', text)
        if h:
            body = re.sub(r'\s*\([^)]*\)\s*$', '', h.group(1)).strip()
            # "== gangleri: ..." is that station's own line; every other header is the run's, shown under both
            who = re.match(r'(gangleri|har): (.*)', body)
            if who:
                ev.append((t, 'stage', who.group(1), who.group(2)))
            elif not body.startswith(('link quality', 'harness faults', 'steps')):   # the end-of-run summary, not a stage
                ev.append((t, 'stage', None, body))
    return ev


def parse_states(run, st, meta):
    """[(rel_s, text, hold_s)] for one station: ale_calls and message states, key-ups."""
    off, start = meta['offset'][st], meta['start']
    out = []
    p = os.path.join(run, f'state-{st}.jsonl')
    if not os.path.exists(p):
        return out
    from datetime import datetime, timezone
    down = {}   # radio -> when the controller's status first read it keyed (tools/state_tap.py, src key)
    for line in open(p, errors='replace'):
        try:
            r = json.loads(line)
        except ValueError:
            continue
        t = r['t'] - off - start
        src = r.get('src')
        if t < 0:
            continue        # the first poll: what was there before the run
        if src == 'ale_call':
            why = r.get('why') or ''
            if 'no longer holds it' in why:
                continue    # the core closing a record whose controller restarted: bookkeeping, not a link ending
            state = r.get('state')
            if state == 'ended' and not (why == 'released' or why.startswith('operator released')):
                w = f'ALE: call ended: {why}' if why else 'ALE: call ended'
            else:
                w = ALE_WORDS.get(state, f'ALE call: {state}')
                if state in ('failed', 'refused') and why:
                    w += f': {why}'
            out.append((t, w, 'ale'))
        elif src == 'msg':
            if str(r.get('id', '')).startswith('DEC-'):
                continue
            words = OUT_WORDS if r.get('dir') == 'out' else IN_WORDS
            if r.get('state') in words:
                out.append((t, ('Outgoing: ' if r.get('dir') == 'out' else 'Incoming: ') + words[r['state']], HOLD_S))
        elif src == 'key':
            radio = r.get('radio')
            if r.get('state') == 'keyed':
                down.setdefault(radio, t)
            elif radio in down:
                secs = max(0.0, t - down[radio])
                out.append((down.pop(radio), f'transmitting: key down {secs:.1f} s', secs + 1.0))
        elif src == 'keylog' and r.get('event') == 'key-up' and r.get('utc'):
            try:
                u = datetime.strptime(r['utc'][:19], '%Y-%m-%dT%H:%M:%S').replace(tzinfo=timezone.utc).timestamp()
                u += float(r['utc'][19:]) if len(r['utc']) > 19 and r['utc'][19] == '.' else 0.0
            except ValueError:
                continue
            secs = float(r.get('seconds') or 0)
            tk = u - off - start
            out.append((max(0.0, tk - secs), f'transmitting: key down {secs:.1f} s', secs + 1.0))
    for t0 in down.values():    # keyed when the tap ended: shown, with no length
        out.append((t0, 'transmitting', 2.0))
    out.sort(key=lambda e: e[0])
    # an ALE state stays until the next ALE state (an hour at most): a link is "linked" for as long as it is
    ale_t = [e[0] for e in out if e[2] == 'ale']
    res = []
    for t, w, hold in out:
        if hold == 'ale':
            i = ale_t.index(t) if t in ale_t else 0
            hold = min((ale_t[i + 1] - t) if i + 1 < len(ale_t) else 600.0, 3600.0)
            hold = max(hold, 1.0)
        res.append((t, w, hold))
    return res


# ---- the transcript ---------------------------------------------------------------------------------------------

# Plain words for what a leg of choice 6 does, keyed on the menu's own section header (leg.log). A header with no entry
# here is shown as the menu printed it.
STAGE_PLAIN = [
    (r'^a test service left', 'Setup: leftover test service cleared, then Gangleri is updated'),
    (r'^--fresh gangleri', 'Setup: Gangleri is updated and checks itself'),
    (r'^--fresh har', 'Setup: Har is updated and checks itself'),
    (r'^T2 on both stations', 'Setup: both stations check themselves together (T2)'),
    (r'^the radio front end', 'Setup: radio front ends read and set'),
    (r'^T3: gale-roundtrip', 'Round trip: Har calls Gangleri, then messages and receipts both ways, from both kiosks'),
    # The call on the channel link quality ranks best (ale_leg.py --lqa) does not say ", which scans", as the menu's
    # other ALE legs do unless GALE_ALE_SCANNING is not "yes".
    (r'^the ALE leg: har calls gangleri, walked', 'ALE call: Har calls Gangleri on the channel link quality ranks best'),
    (r'^the ALE leg: har calls gangleri', 'ALE call: Har calls Gangleri, which is scanning'),
    (r'^Stage 5', 'Stage 5: each station answers and receipts by itself (Gangleri sends to Har, then Har to Gangleri)'),
    (r'^EMCON revokes', 'EMCON: radio silence, every grant revoked, Gangleri then Har'),
    (r'^Stage 6', 'Stage 6: fixed-channel call and 5066 ARQ (Gangleri calls Har, then Har calls Gangleri)'),
    (r'^Stage 7', 'Stage 7: voice, Gangleri to Har and back'),
    (r'^services leave and rejoin', 'Services leave and rejoin the scan, Gangleri then Har'),
    (r'^received ALE word rows', 'Check: received ALE words carry their channel label'),
    (r'^payload modes on the air', 'Payload modes: each mode keyed over the air, Gangleri to Har and back'),
    (r'^opcodes ', 'Check: key-order opcodes read on receive'),
    (r'^gale-key refuses', 'Check: the key service refuses an order not from the station controller'),
    (r'^the bench key', 'Check: bench key, PTT line and first on-air step, into the dummy load'),
    (r'^LQA by service', 'End of run: link quality kept and reported per service'),
    (r'^EMCON off', 'End of run: EMCON off'),
    (r'^ALE answers off', 'End of run: ALE answers off'),
    (r'^standing grants off', 'End of run: standing grants off'),
    (r'^WWV blocks back', 'End of run: WWV blocks back on'),
    (r'^both stations checked before', 'Start: both stations checked before any setup'),
    (r'^the stations, read before', 'Start: both stations read before the run'),
    (r'^T0 and T1 not run', 'Start: the menu checks the stations'),
]


def plain_stage(text):
    for pat, plain in STAGE_PLAIN:
        if re.search(pat, text):
            return plain
    return text


def stage_timeline(run, meta, log=None):
    """[(rel_s, plain heading)] from the run-wide headers, and from a station's own "gangleri: ..." header when its text has
    plain words (any other is a detail, not a stage). Headers the menu printed at one instant, both stations' included, are
    one stage, named by the first of them that has plain words, a run-wide one before a station's."""
    known = lambda x: any(re.search(pat, x) for pat, _ in STAGE_PLAIN)
    raw = sorted(((t, who is not None, txt) for t, _, who, txt in parse_leg(run, meta, log) if who is None or known(txt)),
                 key=lambda e: e[:2])
    groups = []
    for t, _, txt in raw:
        if groups and abs(t - groups[-1][0]) < 0.05:
            groups[-1][1].append(txt)
        else:
            groups.append((t, [txt]))
    out = []
    for t, texts in groups:
        out.append((t, plain_stage(next((x for x in texts if known(x)), texts[0]))))
    return out


def stage_spans(run, meta, total, log=None):
    """[(start_s, end_s, heading)]: each leg's span, from its true start to the next leg's start (the last one to total)."""
    st = stage_timeline(run, meta, log)
    return [(t, st[i + 1][0] if i + 1 < len(st) else total, h) for i, (t, h) in enumerate(st)]


def recorded_gaps(run, meta, total):
    """{station: [(start_s, end_s, reason)]} longer than GAP_S, from the recorder's record, or None when the run has none.
    The record is on this host's clock, as the frames are."""
    rows = capture_events.read(os.path.join(run, 'frames', 'capture-events.jsonl'))
    if rows is None:
        return None
    out = {}
    for st in STATIONS:
        src = f'frames:{st}'
        if not capture_events.ended(rows, src):
            print(f'warning: the capture record of {st} has no end: the recorder died or never ran, and later gaps are not in it',
                  file=sys.stderr, flush=True)
        clipped = ((max(a - meta['start'], 0.0), min(b - meta['start'], total), why)
                   for a, b, why in capture_events.gaps(rows, src, meta['start'] + total))
        out[st] = [(a, b, why) for a, b, why in clipped if b - a > GAP_S]
    return out


def inferred_gaps(times, total):
    """The gaps of a run with no record: where one station's frames are more than GAP_S + 2 apart, marked from GAP_S in."""
    ts = [0.0] + times + [total]
    return [((a + GAP_S) if a > 0 else 0.0, b, 'inferred: the run has no capture record') for a, b in zip(ts, ts[1:]) if b - a > GAP_S + 2]


def transcript_lines(run, meta):
    """[(rel_s, station, text)]: every state either station reported, in time order. Capture notices are not in it."""
    lines = []
    for st in STATIONS:
        for t, text, _ in parse_states(run, st, meta):
            lines.append((t, st, text))
    lines.sort(key=lambda e: e[0])
    return lines


def capture_notices(meta, total, gaps):
    """One record for each capture notice of gaps ({station: [(start_s, end_s, reason)]}), in time order: the video time t,
    the UTC, the station, the kind ('no picture yet', 'no new picture', 'pictures again') and the gap's reason."""
    out = []
    for st in STATIONS:
        for a, b, why in (gaps or {}).get(st, []):
            out.append((a, st, 'no new picture' if a > 0 else 'no picture yet', why))
            if b < total - 5:
                out.append((b, st, 'pictures again', why))
    out.sort(key=lambda e: e[0])
    utc = lambda t: time.strftime('%Y-%m-%dT%H:%M:%S', time.gmtime(t)) + 'Z'
    return [{'t': round(t, 3), 'utc': utc(meta['start'] + t), 'station': st, 'kind': kind, 'reason': why}
            for t, st, kind, why in out]


def vtt_time(t):
    ms = int(round(t * 1000))
    return f'{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d}.{ms % 1000:03d}'


def ass_time(t):
    cs = int(round(t * 100))
    return f'{cs // 360000}:{cs // 6000 % 60:02d}:{cs // 100 % 60:02d}.{cs % 100:02d}'


def clock(t):
    s = int(t)
    return f't + {s // 60:02d}:{s % 60:02d}'


def write_vtt(path, stages, lines, total):
    """One WebVTT of the whole transcript: a cue per line, and a cue at each change of stage."""
    st_end = {t: (stages[i + 1][0] if i + 1 < len(stages) else total) for i, (t, _) in enumerate(stages)}
    cues = [(t, st_end[t], 'STAGE  ' + h) for t, h in stages] + [(t, min(t + 6.0, total), f'{st.capitalize()}: {txt}') for t, st, txt in lines]
    cues.sort(key=lambda c: (c[0], c[2]))
    with open(path, 'w') as f:
        f.write('WEBVTT\n\n')
        for i, (t, end, txt) in enumerate(cues, 1):
            f.write(f'{i}\n{vtt_time(t)} --> {vtt_time(max(end, t + 1.0))}\n{clock(t)}  ' + txt.replace('-->', '->') + '\n\n')


STRIP_LINES = 8
G_COL, H_COL = '&HFFD27F&', '&H7FDFFF&'   # ASS is BGR: light blue for Gangleri, light orange for Har
NONE_COL, HELD_COL = '&H5050FF&', '&H00BFFF&'   # red: no capture; amber: the picture is held
CLOCK_W = 210      # the clock's room at the right end of the header, which Har's mark stays clear of


def age_text(s):
    s = int(s)
    return f'{s // 3600}:{s // 60 % 60:02d}:{s % 60:02d}' if s >= 3600 else f'{s // 60:02d}:{s % 60:02d}'


def held_marks(shown, gaps, total):
    """[(start_s, end_s, text, colour)] for one panel, one a second, from GAP_S after the capture of the picture on screen
    until another picture replaces it. shown: [(capture time, path)]. NO CAPTURE inside one of gaps, else HELD."""
    out = []
    times = [t for t, _ in shown if t < total]
    for t, nxt in zip(times, times[1:] + [total]):
        age = int(GAP_S)
        while t + age < nxt - 0.001:
            at = t + age
            if at >= 0:     # a picture taken before the run's start ages from its capture
                none = any(a <= at < b for a, b, _ in gaps)
                what, colour = ('NO CAPTURE  last picture', NONE_COL) if none else ('HELD  picture', HELD_COL)
                out.append((at, min(at + 1, nxt), f'{what} {age_text(age)} old  picture from {clock(max(t, 0))}', colour))
            age += 1
    return out


def write_ass(path, stages, lines, total, marks=None):
    """The burned-in view: station labels over the panels, the clock, and under both panels one strip, the stage as a
    heading and the last STRIP_LINES transcript lines, each tagged with its station."""
    gw = PANEL_G_W
    head = (f'[Script Info]\nScriptType: v4.00+\nPlayResX: {CANVAS_W}\nPlayResY: {CANVAS_H}\nWrapStyle: 2\nScaledBorderAndShadow: yes\n\n'
            '[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, '
            'Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n'
            f'Style: T,{MONO},26,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,0,0,7,24,24,{HEAD_H + PANEL_H + 10},1\n'
            f'Style: C,{FONT},36,&H0000FFFF,&H000000FF,&H00000000,&H00000000,1,0,0,0,100,100,0,0,1,0,0,9,0,24,10,1\n'
            f'Style: N,{FONT},36,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,1,0,0,0,100,100,0,0,1,0,0,7,24,0,10,1\n'
            f'Style: M,{FONT},26,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,1,0,0,0,100,100,0,0,1,0,0,9,0,24,16,1\n\n'
            '[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n')
    ev = [f'Dialogue: 0,{ass_time(0)},{ass_time(total)},N,,0,0,0,,Gangleri',
          f'Dialogue: 0,{ass_time(0)},{ass_time(total)},N,,{gw + PANEL_GAP + 24},0,0,,Har']
    for k in range(int(total) + 1):
        ev.append(f'Dialogue: 2,{ass_time(k)},{ass_time(min(k + 1, total))},C,,0,0,0,,{clock(k)}')
    for st, right in (('gangleri', CANVAS_W - PANEL_G_W + 24), ('har', CLOCK_W + 24)):
        ev += [f'Dialogue: 3,{ass_time(a)},{ass_time(b)},M,,0,{right},0,,{{\\c{col}}}{text}'
               for a, b, text, col in (marks or {}).get(st, [])]
    cuts = sorted({0.0, total} | {t for t, _ in stages} | {t for t, _, _ in lines})
    st_t = [t for t, _ in stages]
    ln_t = [t for t, _, _ in lines]
    esc = lambda s: s.replace('{', '(').replace('}', ')')
    for a, b in zip(cuts, cuts[1:]):
        if b - a < 0.05:
            continue
        i = bisect.bisect_right(st_t, a + 1e-6) - 1
        heading = stages[i][1] if i >= 0 else 'Start'
        j = bisect.bisect_right(ln_t, a + 1e-6)
        shown = lines[max(0, j - STRIP_LINES):j]
        body = [f'{{\\b1\\c&H00FFFF&}}{esc(heading)}{{\\b0}}']
        for t, st, txt in shown:
            col = G_COL if st == 'gangleri' else H_COL
            body.append(f'{{\\c{col}}}{int(t) // 60:02d}:{int(t) % 60:02d}  {st.capitalize():<8} {{\\c&HFFFFFF&}}{esc(txt)}')
        ev.append(f'Dialogue: 1,{ass_time(a)},{ass_time(b)},T,,0,0,0,,' + '\\N'.join(body))
    open(path, 'w').write(head + '\n'.join(ev) + '\n')


def subs(run, outdir, meta=None, total=None, log=None, gaps=None, pictures=None):
    """Writes outdir/t6-transcript.vtt, outdir/video.ass and outdir/t6-capture-notices.jsonl. pictures
    ({station: [(capture time, path)]}, the pictures shown) adds the held-picture marks; build has them."""
    meta = meta or load_meta(run)
    total = total or (meta['end'] - meta['start'] + 3.0)
    stages = stage_timeline(run, meta, log)
    if gaps is None:
        gaps = recorded_gaps(run, meta, total)
    lines = transcript_lines(run, meta)
    with open(os.path.join(outdir, NOTICES), 'w') as f:
        f.writelines(json.dumps(n) + '\n' for n in capture_notices(meta, total, gaps))
    write_vtt(os.path.join(outdir, 't6-transcript.vtt'), stages, lines, total)
    marks = {st: held_marks(shown, (gaps or {}).get(st, []), total) for st, shown in (pictures or {}).items()}
    write_ass(os.path.join(outdir, 'video.ass'), stages, lines, total, marks)
    return stages, lines


# ---- the pictures: which one is on screen when ---------------------------------------------------------------

HDR_BOX = (0.0, 4, 0.22, 28)     # the title bar's left: the screen's name (y in pixels, x as a share of the width)
SAME_SCREEN = 0.02               # mean grey difference of two headers, as a share of 255: below it the same screen
CHANGE_PX = 0.002                # share of the 256x160 picture whose pixels changed (not counting the clock): a real change
MIN_FLIP_RUNS = 4                # screens in alternation: A B A B or more


def signatures(run, outdir):
    """Per captured frame: (station, rel_s, path, header bits, small grey picture). Cached in outdir."""
    import pickle
    import numpy as np
    from PIL import Image
    meta = load_meta(run)
    cache = os.path.join(outdir, 'frame-signatures-v2.pkl')   # v2: stations by tag, not by size
    if os.path.exists(cache):
        return pickle.load(open(cache, 'rb'))
    out = []
    for line in open(os.path.join(run, 'frames', 'frames.jsonl')):
        r = json.loads(line)
        if 'file' not in r:
            continue
        path = os.path.join(run, 'frames', r['file'])
        try:
            im = Image.open(path)
            im.load()
        except OSError:
            continue
        # The station is the recorder's tag, from the walk's socket name at capture (A and B of the walk are not one
        # station all run, so the tag is never taken from the display size)
        st = r.get('station')
        if st not in STATIONS:
            continue
        w, _ = im.size
        g = im.convert('L')
        hdr = np.asarray(g.crop((0, HDR_BOX[1], int(w * HDR_BOX[2]), HDR_BOX[3])).resize((176, 24), Image.BILINEAR)).astype(np.float32)
        small = np.asarray(g.resize((256, 160), Image.BILINEAR)).astype(np.int16)
        small[:7, 150:] = 0     # the title bar's clock ticks every second: not a change
        out.append((st, r['at'] / 1000.0 - meta['start'], path, hdr, small))
    pickle.dump(out, open(cache, 'wb'))
    return out


def screen_keys(frames):
    """A screen number per frame: a header within SAME_SCREEN of a screen already seen is that screen."""
    import numpy as np
    reps, keys = [], []
    for _, _, _, hdr, _ in frames:
        k = next((i for i, rp in enumerate(reps) if np.abs(rp - hdr).mean() / 255 < SAME_SCREEN), None)
        if k is None:
            reps.append(hdr)
            k = len(reps) - 1
        keys.append(k)
    return keys


def changed(a, b):
    import numpy as np
    return (np.abs(a - b) > 30).mean() > CHANGE_PX


def flip_stretches(frames, keys):
    """Stretches where the walk bounces between two screens: >= MIN_FLIP_RUNS runs alternating X Y X Y ...
    [(first frame index, last frame index (inclusive), key X, key Y)]."""
    runs = []   # [key, first index, last index]
    for i, k in enumerate(keys):
        if runs and runs[-1][0] == k:
            runs[-1][2] = i
        else:
            runs.append([k, i, i])
    out, i = [], 0
    while i < len(runs) - 1:
        x, y = runs[i][0], runs[i + 1][0]
        j = i + 1
        while j + 1 < len(runs) and runs[j + 1][0] == (x if (j - i) % 2 else y) and x != y:
            j += 1
        if j - i + 1 >= MIN_FLIP_RUNS and x != y:
            out.append((runs[i][1], runs[j][2], x, y))
            i = j + 1
        else:
            i += 1
    return out


def watched(frames, keys, a, b, x, y):
    """Which of the two screens the walk is watching in a..b: the one whose content changes (most changes between
    its consecutive frames); a tie goes to the one the walk settles on, the last run's."""
    n = {x: 0, y: 0}
    prev = {}
    for i in range(a, b + 1):
        k = keys[i]
        if k in prev and changed(frames[i][4], frames[prev[k]][4]):
            n[k] += 1
        prev[k] = i
    if n[x] != n[y]:
        return (x if n[x] > n[y] else y), n
    return keys[b], n


def shown_pictures(frames, keys):
    """[(rel_s, path)] for one station: a picture is shown when its screen is new or its content really changed, and
    in a flip stretch only the watched screen's frames count. Also the stretches, for the report."""
    skip, stretches = set(), []
    for a, b, x, y in flip_stretches(frames, keys):
        w, n = watched(frames, keys, a, b, x, y)
        other = y if w == x else x
        for i in range(a, b + 1):
            if keys[i] == other:
                skip.add(i)
        stretches.append({'from_s': round(frames[a][1], 1), 'to_s': round(frames[b][1], 1), 'screens': [x, y], 'watched': w,
                          'changes': {str(k): v for k, v in n.items()}, 'frames': b - a + 1,
                          'frames_dropped': sum(1 for i in range(a, b + 1) if i in skip)})
    shown, last = [], None
    for i, (st, t, path, hdr, small) in enumerate(frames):
        if i in skip:
            continue
        if last is None or keys[i] != keys[last] or changed(small, frames[last][4]):
            shown.append((t, path))
            last = i
    return shown, stretches


def size_check(frames):
    """How many of one station's frames are not at that station's display size (a check on the tag, not a classifier)."""
    from PIL import Image
    want = next(sz for sz, who in DISPLAY.items() if who == frames[0][0]) if frames else None
    bad = 0
    for f in frames:
        with Image.open(f[2]) as im:
            bad += im.size != want
    return bad


def panel_size(shown, st):
    """The size of the pictures a panel's stream starts with: the black lead-in must match it, or ffmpeg drops the lead-in."""
    from PIL import Image
    if shown:
        with Image.open(shown[0][1]) as im:
            return im.size
    return next(sz for sz, who in DISPLAY.items() if who == st)


def frame_plan(run, outdir, total):
    """Per station: shown pictures, capture gaps, and flip stretches; the ffconcat file for each picture's own duration."""
    from PIL import Image
    sigs = signatures(run, outdir)
    recorded = recorded_gaps(run, load_meta(run), total)
    plan = {}
    for st in STATIONS:
        fr = sorted((s for s in sigs if s[0] == st), key=lambda s: s[1])
        keys = screen_keys(fr)
        shown, stretches = shown_pictures(fr, keys)
        # the size of this panel's first picture: a change of size in a stream makes ffmpeg drop the black lead-in
        size = panel_size(shown, st)
        black = os.path.join(outdir, f'black-{st}-{size[0]}x{size[1]}.jpg')
        Image.new('RGB', size).save(black)
        seq = [(0.0, black)] + [(max(t, 0.001), p) for t, p in shown if t < total]
        out = ['ffconcat version 1.0']
        for (t, p), nxt in zip(seq, seq[1:] + [(total, None)]):
            out += [f"file '{p}'", f'duration {max(nxt[0] - t, 0.001):.3f}']
        out.append(f"file '{seq[-1][1]}'")
        path = os.path.join(outdir, f'frames-{st}.ffconcat')
        text = '\n'.join(out) + '\n'
        if not os.path.exists(path) or open(path).read() != text:    # unchanged: the panel made from it stays
            open(path, 'w').write(text)
        gaps = inferred_gaps([s[1] for s in fr], total) if recorded is None else recorded[st]
        plan[st] = {'concat': path, 'captured': len(fr), 'size_mismatch': size_check(fr), 'panel_size': size, 'shown': len(shown), 'stretches': stretches, 'gaps': gaps,
                    'gaps_from': 'inferred' if recorded is None else 'record',
                    'frames': fr, 'keys': keys, 'shown_list': shown}
    return plan


def evidence(plan, outdir, st='har', window_s=30.0, cols=10):
    """flip-evidence.png: the first window_s of one flip stretch, as the old fixed-rate build showed it (every captured
    frame, the walk's two screens bouncing, screen number in brackets) and as the filter shows it (only the
    watched screen, a picture only when it changes)."""
    from PIL import Image, ImageDraw
    p = plan[st]
    if not p['stretches']:
        return None
    # the window with the most bounces: its start is a run boundary inside a stretch, and it ends at the stretch's end
    ts, ks = [f[1] for f in p['frames']], p['keys']
    best = None
    for st_ in p['stretches']:
        for i, t0 in enumerate(ts):
            if not st_['from_s'] <= t0 <= st_['to_s'] or (i and ks[i] == ks[i - 1]):
                continue
            hi = min(t0 + window_s, st_['to_s'])
            n = sum(1 for j in range(i + 1, len(ts)) if ts[j] <= hi and ks[j] != ks[j - 1])
            if best is None or n > best[0]:
                best = (n, t0, hi)
    _, a, b = best
    before = [(t, path, f' [{k}]') for (_, t, path, _, _), k in zip(p['frames'], p['keys']) if a <= t <= b]
    after = [(t, path, '') for t, path in p['shown_list'] if a <= t <= b]
    tw, th, lab = 240, 135, 14

    def block(items):
        rows = max(1, -(-len(items) // cols))
        im = Image.new('RGB', (cols * tw, rows * (th + lab)), (20, 20, 20))
        d = ImageDraw.Draw(im)
        for c, (t, path, tag) in enumerate(items):
            x, y = (c % cols) * tw, (c // cols) * (th + lab)
            im.paste(Image.open(path).convert('RGB').resize((tw, th)), (x, y))
            d.text((x + 3, y + th), f't+{int(t) // 60:02d}:{int(t) % 60:02d}{tag}', fill=(255, 255, 255))
        return im
    b1, b2 = block(before), block(after)
    out = Image.new('RGB', (cols * tw, b1.height + b2.height + 40), (0, 0, 0))
    d = ImageDraw.Draw(out)
    d.text((4, 4), f'{st} from {a:.0f} s to {b:.0f} s.  BEFORE: every captured frame (one a second; screen number in brackets), the walk bouncing between two screens ({len(before)} pictures)', fill=(255, 255, 0))
    out.paste(b1, (0, 20))
    d.text((4, b1.height + 24), f'AFTER: only the watched screen, a picture only when it really changes ({len(after)} pictures)', fill=(0, 255, 0))
    out.paste(b2, (0, b1.height + 40))
    path = os.path.join(outdir, 'flip-evidence.png')
    out.save(path)
    return path


# ---- video ------------------------------------------------------------------------------------------------

def build(run, outdir, log=None):
    """Everything goes to outdir; RUN is only read. offsets.json in outdir (from `align`) refines the ssh-measured offsets."""
    os.makedirs(outdir, exist_ok=True)
    meta = load_meta(run)
    ofile = os.path.join(outdir, 'offsets.json')
    if os.path.exists(ofile):
        meta['offset'].update(json.load(open(ofile)))
    total = meta['end'] - meta['start'] + 3.0
    out = os.path.join(outdir, 't6-gangleri-har.mp4')
    for st in STATIONS:
        if not os.path.exists(os.path.join(outdir, f'audio-{st}.wav')) or os.path.exists(ofile) and \
                os.path.getmtime(ofile) > os.path.getmtime(os.path.join(outdir, f'audio-{st}.wav')):
            print('audio', st, build_wav(run, st, meta, total, outdir), flush=True)
    plan = frame_plan(run, outdir, total)
    report = {st: {k: plan[st][k] for k in ('captured', 'shown', 'stretches', 'gaps', 'gaps_from', 'size_mismatch', 'panel_size')} for st in STATIONS}
    json.dump(report, open(os.path.join(outdir, 'flip-report.json'), 'w'), indent=1)
    for st in STATIONS:
        print('frames', st, 'captured', plan[st]['captured'], 'shown', plan[st]['shown'], 'flip stretches', len(plan[st]['stretches']),
              'gaps', len(plan[st]['gaps']), f"({plan[st]['gaps_from']})", 'frames not at the display size', plan[st]['size_mismatch'], flush=True)
    print('evidence', evidence(plan, outdir), flush=True)
    subs(run, outdir, meta, total, log, {st: plan[st]['gaps'] for st in STATIONS},
         {st: plan[st]['shown_list'] for st in STATIONS})
    # Each panel is made on its own first: a picture can hold for many minutes, and the fps filter would hand
    # hstack thousands of copies of one picture while it waits for the other panel's next one.
    panels = {}
    for st, w in (('gangleri', PANEL_G_W), ('har', PANEL_H_W)):
        panels[st] = os.path.join(outdir, f'panel-{st}.mp4')
        if os.path.exists(panels[st]) and os.path.getmtime(panels[st]) > os.path.getmtime(plan[st]['concat']):
            continue    # the same pictures as the panel already made
        vf = (f'scale={w}:{PANEL_H}:force_original_aspect_ratio=decrease,'
              f'pad={w}:{PANEL_H}:(ow-iw)/2:(oh-ih)/2:black,setsar=1,fps={FPS},format=yuv420p')
        subprocess.run(['nice', '-n', '19', 'ffmpeg', '-y', '-hide_banner', '-loglevel', 'error', '-threads', '2',
                        '-f', 'concat', '-safe', '0', '-i', plan[st]['concat'], '-vf', vf, '-t', f'{total:.2f}',
                        '-c:v', 'libx264', '-preset', 'ultrafast', '-crf', '14', panels[st]], check=True)
    ass = os.path.join(outdir, 'video.ass')
    fc = (f'[0:v][1:v]hstack=inputs=2,pad={CANVAS_W}:{CANVAS_H}:0:{HEAD_H}:black,'
          f"subtitles=filename='{ass}',format=yuv420p[v];"
          '[2:a]aformat=channel_layouts=mono[l];[3:a]aformat=channel_layouts=mono[r];'
          '[l][r]join=inputs=2:channel_layout=stereo:map=0.0-FL|1.0-FR[a]')
    cmd = ['nice', '-n', '19', 'ffmpeg', '-y', '-hide_banner', '-loglevel', 'warning', '-threads', '3',
           '-i', panels['gangleri'], '-i', panels['har'],
           '-i', os.path.join(outdir, 'audio-gangleri.wav'), '-i', os.path.join(outdir, 'audio-har.wav'),
           '-filter_complex', fc, '-map', '[v]', '-map', '[a]', '-t', f'{total:.2f}',
           '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '27', '-c:a', 'aac', '-b:a', '128k', '-movflags', '+faststart', out]
    subprocess.run(cmd, check=True)
    return out


def align(run, outdir, write=False):
    """Check the stations' clocks against each other from the run's own data. A station's `sent` row ends when its
    transmission ends, and that transmission is a burst in the other station's receive audio, so
    d_G = (Gangleri's sent time) - (end of the burst in Har's audio) = L + e_G - e_H, and d_H likewise = L + e_H - e_G,
    with L the delay between the burst's end and the row, the same both ways, and e each station's clock error left
    after the ssh offsets. So e_G - e_H = (d_G - d_H) / 2. Prints that and the counts. With write=True it is applied to
    Har's offset in outdir/offsets.json; by default it is only reported, because its spread (IQR) is wider than the
    ssh measurement's own error."""
    import numpy as np
    import wave
    meta = load_meta(run)
    ofile = os.path.join(outdir, 'offsets.json')
    if os.path.exists(ofile):
        meta['offset'].update(json.load(open(ofile)))
    env = {}
    for st in STATIONS:
        w = wave.open(os.path.join(outdir, f'audio-{st}.wav'))
        x = np.frombuffer(w.readframes(w.getnframes()), dtype='<i2').astype(float)
        n = len(x) // 480 * 480
        env[st] = np.sqrt((x[:n].reshape(-1, 480) ** 2).mean(axis=1))   # 10 ms blocks
    d = {}
    for tx, rx, thr in (('gangleri', 'har', 1000.0), ('har', 'gangleri', 2500.0)):
        ds = []
        for r in parse_raw(run, tx):
            if r.get('src') != 'msg' or r.get('state') != 'sent' or r.get('dir') != 'out' or str(r.get('id', '')).startswith('DEC-'):
                continue
            T = r['t'] - meta['offset'][tx] - meta['start']
            lo, hi = int((T - 4.0) * 100), int((T + 1.0) * 100)
            idx = np.nonzero(env[rx][lo:hi] > thr)[0]
            if len(idx) >= 30:
                ds.append(T - (lo + idx[-1] + 1) / 100)
        d[tx] = ds
    res = {'n_gangleri': len(d['gangleri']), 'n_har': len(d['har'])}
    if d['gangleri'] and d['har']:
        dg, dh = float(np.median(d['gangleri'])), float(np.median(d['har']))
        res.update(d_gangleri_s=dg, d_har_s=dh, e_gangleri_minus_e_har_s=(dg - dh) / 2,
                   iqr_gangleri=[float(v) for v in np.percentile(d['gangleri'], [25, 75])],
                   iqr_har=[float(v) for v in np.percentile(d['har'], [25, 75])])
        if write:
            json.dump({'har': meta['offset']['har'] + (dg - dh) / 2}, open(ofile, 'w'))
    print(json.dumps(res))
    return res


def parse_raw(run, st):
    p = os.path.join(run, f'state-{st}.jsonl')
    for line in open(p, errors='replace'):
        try:
            yield json.loads(line)
        except ValueError:
            continue


if __name__ == '__main__':
    a = sys.argv[1:]
    if a[:1] == ['stamp']:
        stamp()
    elif a[:1] == ['audio'] and len(a) == 3:
        m = load_meta(a[1])
        os.makedirs(a[2], exist_ok=True)
        for s_ in STATIONS:
            print(build_wav(a[1], s_, m, m['end'] - m['start'] + 3.0, a[2]))
    elif a[:1] == ['align'] and len(a) == 3:
        align(a[1], a[2])
    elif a[:1] == ['evidence'] and len(a) == 3:
        m_ = load_meta(a[1])
        print(evidence(frame_plan(a[1], a[2], m_['end'] - m_['start'] + 3.0), a[2]))
    elif a[:1] == ['subs'] and len(a) == 3:
        st_, ln_ = subs(a[1], a[2])
        print(len(st_), 'stages', len(ln_), 'lines')
    elif a[:1] == ['build'] and len(a) >= 3:
        print(build(a[1], a[2], a[3] if len(a) > 3 else None))
    else:
        print(__doc__)
        sys.exit(2)
