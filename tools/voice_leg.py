#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Stage 7's station voice step, a walk on the stations' kiosks into the dummy loads (docs/gale-voice.md, "The
station voice step"). scripts/test-menu.sh runs it in choice 6 after T3 and the ALE leg.

  python3 -I tools/voice_leg.py [--clips DIR] [--all] [--bare-from DIR] [--melpe-library SO]

Alex, 2026-12-03, in the question dialog: Stage 7's station voice test is a scripted step of choice 6 ("Script it
into choice 6"), and "But i provide the voice files, me recording myself identifying". So the source is a WAV he
recorded, in DIR (default ~/.local/share/greybeard-ale/testdata/voice on saga: test data, never in a repo). The
newest WAV there is the source clip; --all takes every one, newest first. The clip is his voice identifying himself:
it is a station value. Nothing here prints, logs or writes its name, its words or its path's last part; it is "the
source clip".

In order:
  1. The source clip: the newest WAV in DIR (or each, with --all). None: "refused: no source clip in DIR", exit 2.
  2. Each station's address in the run's service from the bare files (as the ALE leg reads them), and each station's
     voice profiles from its core's services_list (read only): the service's radio.voice_modes. Codec2 700C goes on
     1200S, MELPe 600, 1200 and 2400 on 600V, 1200V and 2400V. A profile enabled at one station and not the other
     fails; none enabled at either refuses, exit 2. The MELPe profiles are skipped, "MELPe not installed: skipped",
     only when the MELPe streaming library is absent: this host has none and no third_party/melpe to build it from,
     or a station's controller reports its library missing (MARS members side-load MELPe, Alex 2026-12-05).
  3. The source clip encoded for each profile, in this run's scratch (deleted at the end): resampled to 8 kHz mono
     as gale_voice reads speech, trimmed to what the profile carries in one burst, then c2enc 700C, or gale_voice's
     MELPe streaming encoder at the profile's rate. One clip is one burst, and the core refuses a burst over the SIS
     MTU its station controller binds (2048 bytes), so a source longer than the profile's limit (max_seconds) less
     0.5 s is cut, as PCM, at the middle of the quietest 20 ms window in the second before that point. The length
     used is logged per profile, in seconds only. A clip whose decoded id either station already holds (an earlier
     run's) is padded with whole frames of silence, within the margin, until it is new, so every send is a fresh
     decode at the far station. A source clip shorter than 1 s, or one that cannot be read, refuses, exit 2.
  4. For each direction (Gangleri to Har, then Har to Gangleri) and each profile: e2e-roundtrip/voice.spec.ts's T3
     voice test, both kiosks through their relays. At the sending kiosk: MSG-COMPOSE, the far station's address in
     To, the profile, the clip, Send voice clip, then y to the normal send question, which must name the profile's
     payload mode. At the far kiosk: MSG-INBOX, the newly decoded clip, Enter (MSG-VIEW), then Play speech. Every
     act is a key through the relay, but the clip: the kiosk has no file chooser a walk can work, so the clip is put
     in COMPOSE's clip field from the page, as a chooser would. Screens are read as text, never as pictures.
  5. The pass, per direction and profile (#164: on the air one bit error must not fail a clip that arrived and plays).
     The far clip is found by the send it belongs to, not by its bytes: the far core records no sender and no serial
     for a voice clip, so it is the one in-box DEC- row new since the send whose reception is the controller's, in the
     run's service, naming the profile (voice.ts RECEIVED_MATCH); none, or more than one, fails and says which. It
     passes when it arrived, its reception names the profile's burst (codec2-700c on 1200S; melpe-600, melpe-1200 and
     melpe-2400 on 600H, 1200H and 2400S as reported by live receive), the
     far core decodes its speech (voice_audio, read whole) and the far kiosk plays it. Its bytes are compared with the
     clip sent: each differing byte is reported (offset and both values), never gating. When the bytes are the same,
     the far speech must also be the sample-for-sample direct decode of the clip sent (the trimmed copy, as sent), as
     T1 checks it. A MEASURED line gives the time from y on the send question to the far core's playback-ready; it
     never gates.
  6. Both kiosks home (MAIN), as T3's RESTORE leaves them, once the walk ran, whatever happened.

Exit 0 pass, 1 fail (any check), 2 refused before anything went on the air, 3 driver error (a tunnel, the coders, the
test runner). It asks nothing (ROADMAP 4.1 rule 13).
"""
import argparse
import base64
import datetime
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import wave

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, HERE)
import mode_table  # noqa: E402

import gale_voice  # noqa: E402
import link_quality as lq  # noqa: E402

CLIPS = os.path.expanduser("~/.local/share/greybeard-ale/testdata/voice")
# Each profile: its kiosk name (core/voice.ts), the payload mode the send question names, the reception mode the far
# core reports (600V and 1200V share the Harris preambles),
# the modem rate it goes at, and its encoder.
PROFILES = {
    "codec2-700c": {"name": "Codec2 700C", "send": "1200S", "heard": "1200S", "bps": 1200, "suffix": ".c2"},
    "melpe-600": {"name": "MELPe 600", "send": "600V", "heard": "600H", "bps": 600, "suffix": ".melpe"},
    "melpe-1200": {"name": "MELPe 1200", "send": "1200V", "heard": "1200H", "bps": 1200, "suffix": ".melpe"},
    "melpe-2400": {"name": "MELPe 2400", "send": "2400V", "heard": "2400S", "bps": 2400, "suffix": ".melpe"},
}
ORDER = tuple(PROFILES)
PAIR = ("gangleri", "har")
# One clip is one burst, and the core refuses a burst over the SIS MTU its station controller binds (core.cpp send:
# "too long for one burst: N bytes, the station controller takes 2048"; tools/sis.py MTU, STANAG 5066 Annex A's 2048).
# COMPOSE takes up to 8192 (Compose.tsx sendVoice), which the controller route never sends.
CLIP_MAX = 2048
MAX_PAD = 64             # frames of silence tried, at most, to make a clip new to both stations
VOICE_TEST = "T3 voice: both kiosks through their relays"
RESULT = "voice-t3"
PW_TIMEOUT_S = 30 * 60
NPM_CI_S = 15 * 60


# Mention the known #190 legs on success. Every miss needs the same evidence.
KNOWN_LINK_FAILS = {
    ("gangleri", "har", "melpe-2400"): 190,
    ("har", "gangleri", "melpe-2400"): 190,
}
NO_DECODE_STEP = "the far core has the decoded clip ready for playback"      # voice.ts VOICE_STEPS[2]
NO_DECODE_ERROR = "zero rows match this send's clip"                        # voice.ts receivedClip


class Refused(Exception):
    """Refused before anything went on the air (exit 2)."""


# ---- the source clip ------------------------------------------------------------------------------------------

def find_clips(folder):
    """Every WAV in folder (any letter case of .wav, regular files only), newest first. [] when there is none or the
    folder is not there."""
    try:
        names = os.listdir(folder)
    except OSError:
        return []
    found = [os.path.join(folder, n) for n in names
             if n.lower().endswith(".wav") and os.path.isfile(os.path.join(folder, n))]
    return sorted(found, key=lambda p: (os.path.getmtime(p), p), reverse=True)


def pick_clips(folder, every=False):
    """The source clips this run sends: the newest WAV in folder, or each with every. Refused when there is none."""
    found = find_clips(folder)
    if not found:
        raise Refused(f"no source clip in {folder}")
    return found if every else found[:1]


def which_words(n_found, n_used):
    """How the run names the clips it took, with no name in it."""
    if n_used == 1:
        return f"the source clip: the newest of {n_found} WAV file{'s' if n_found != 1 else ''} in the clip folder"
    return f"the source clips: all {n_used} WAV files in the clip folder, newest first"


# ---- encoding, at run time, into the run's scratch -----------------------------------------------------------

def frame_samples(profile):
    """Samples of 8 kHz speech in one frame of the profile's coder."""
    if profile == "codec2-700c":
        return 320                                  # 40 ms (gale_voice.CODEC2 mode 8)
    rate = int(profile.split("-")[1])
    return next(s for r, _, s in gale_voice.MELPE_PROFILES if r == rate)


def frame_bytes(profile):
    """(header bytes, bytes per frame) of the profile's clip container."""
    if profile == "codec2-700c":
        return gale_voice.HEADER_BYTES, 4                  # 28 bits per 40 ms frame, packed in whole bytes
    rate = int(profile.split("-")[1])
    return 6, next(b for r, b, _ in gale_voice.MELPE_PROFILES if r == rate)


def max_seconds(profile):
    """The longest speech the profile carries in one clip: whole frames within the kiosk's CLIP_MAX bytes and within
    the transport MTU."""
    header, size = frame_bytes(profile)
    most = CLIP_MAX
    return (most - header) // size * frame_samples(profile) / gale_voice.RATE


MIN_SECONDS = 1.0         # a source clip shorter than this refuses (exit 2)
TRIM_MARGIN_S = 0.5       # a trimmed clip ends this far inside its profile's single-burst limit
CUT_WINDOW = 160          # 20 ms at 8 kHz: the cut falls at the middle of the quietest such window
CUT_SEARCH_S = 1.0        # ... looked for in the last second before the trim point
CUT_STEP = 40             # 5 ms between the windows tried


def source_pcm(source):
    """The source clip as 8 kHz mono 16-bit samples, as gale_voice reads speech. Refused (exit 2) when it cannot be
    read or is shorter than MIN_SECONDS; the message never names the clip."""
    try:
        pcm = gale_voice.read_speech(source)
    except gale_voice.Refused:
        raise Refused("the source clip is not a 16-bit PCM WAV gale_voice can read") from None
    seconds = len(pcm) / 2 / gale_voice.RATE
    if seconds < MIN_SECONDS:
        raise Refused(f"the source clip is {seconds:.1f} s; it must be at least {MIN_SECONDS:g} s")
    return pcm


def quietest_cut(pcm, end):
    """The sample to cut at: the middle of the quietest 20 ms window that ends at or before sample end, looked for
    in the CUT_SEARCH_S before it (the earliest such window on a tie)."""
    import array
    x = array.array("h")
    x.frombytes(pcm[:2 * end])
    if sys.byteorder != "little":
        x.byteswap()
    lo = max(0, end - int(CUT_SEARCH_S * gale_voice.RATE))
    best, at = None, end - CUT_WINDOW // 2
    for start in range(lo, end - CUT_WINDOW + 1, CUT_STEP):
        e = sum(v * v for v in x[start:start + CUT_WINDOW])
        if best is None or e < best:
            best, at = e, start + CUT_WINDOW // 2
    return at


def trim_pcm(pcm, profile):
    """(pcm, seconds used, trimmed): the source as the profile carries it in one burst. A source longer than the
    profile's limit less TRIM_MARGIN_S is cut at the quietest 20 ms window before that point (quietest_cut)."""
    target = int((max_seconds(profile) - TRIM_MARGIN_S) * gale_voice.RATE)
    n = len(pcm) // 2
    if n <= target:
        return pcm, n / gale_voice.RATE, False
    cut = quietest_cut(pcm, target)
    return pcm[:2 * cut], cut / gale_voice.RATE, True


def used_words(profile, seconds, trimmed):
    """The log line for the length a profile sends: seconds only, never the clip's name or words."""
    return (f"{PROFILES[profile]['name']}: {seconds:.1f} s of the source clip"
            + (f" (trimmed to fit one burst: at most {max_seconds(profile):.1f} s, less {TRIM_MARGIN_S:g} s)"
               if trimmed else ""))


def encode_profile(source, profile, work, pad_frames=0):
    """The source WAV encoded for profile, as the station's kiosk sends it: read and resampled to 8 kHz mono as
    gale_voice reads speech, trimmed to the profile's single burst (trim_pcm), pad_frames whole frames of silence
    added, then c2enc 700C or the MELPe streaming encoder. (the clip's bytes, seconds of the source used,
    trimmed); its files stay in work."""
    if profile not in PROFILES:
        raise Refused(f"no voice profile {profile}")
    pcm, seconds, trimmed = trim_pcm(source_pcm(source), profile)
    pcm += bytes(2 * frame_samples(profile) * pad_frames)
    frames = -(-len(pcm) // (2 * frame_samples(profile)))    # the coder pads the last frame whole
    if frames * frame_samples(profile) / gale_voice.RATE > max_seconds(profile):
        raise RuntimeError(f"{PROFILES[profile]['name']}: {pad_frames} frames of padding take the clip past one burst")
    speech = os.path.join(work, f"speech-{profile}-{pad_frames}.wav")
    with wave.open(speech, "wb") as w:
        w.setparams((1, 2, gale_voice.RATE, 0, "NONE", "not compressed"))
        w.writeframes(pcm)
    out = os.path.join(work, f"clip-{profile}-{pad_frames}{PROFILES[profile]['suffix']}")
    try:
        if profile == "codec2-700c":
            gale_voice.encode(speech, out, "700C")
        else:
            gale_voice.encode_melpe(speech, out, int(profile.split("-")[1]))
    except gale_voice.Refused as e:
        raise RuntimeError(f"{PROFILES[profile]['name']}: the encoder refused the trimmed clip: {e}") from None
    finally:
        os.remove(speech)
    with open(out, "rb") as f:
        data = f.read()
    if len(data) > CLIP_MAX:
        raise RuntimeError(f"{PROFILES[profile]['name']}: the trimmed clip encoded to {len(data)} bytes, over one burst")
    return data, seconds, trimmed


def air_seconds(profile, nbytes):
    """About how long the clip's bytes take on the air at the profile's modem rate (no preamble counted)."""
    return 8 * nbytes / PROFILES[profile]["bps"]


def decoded_id(clip):
    """The far core's id for the clip's decode (core.cpp decode_in: DEC- and its sha256's first 12)."""
    return "DEC-" + hashlib.sha256(clip).hexdigest()[:12]


def fresh_clip(source, profile, work, held):
    """(clip bytes, the path it is at, pad frames, seconds of the source used, trimmed): the first encoding, from no
    padding up, whose decoded id held(id) says no station holds. The padding stays within the profile's one burst
    (the trim's margin); RuntimeError (a driver error) when none of it makes the clip new."""
    pcm, _, _ = trim_pcm(source_pcm(source), profile)
    room = int((max_seconds(profile) * gale_voice.RATE - len(pcm) // 2) // frame_samples(profile)) - 1
    for pad in range(max(0, min(MAX_PAD, room)) + 1):
        data, seconds, trimmed = encode_profile(source, profile, work, pad)
        if not held(decoded_id(data)):
            return data, os.path.join(work, f"clip-{profile}-{pad}{PROFILES[profile]['suffix']}"), pad, seconds, trimmed
    raise RuntimeError(f"{PROFILES[profile]['name']}: every padding that fits one burst gives a clip a station "
                       f"already holds")


def direct_pcm(clip, work):
    """The clip's speech by a direct decode, as the far controller decodes it (gale_voice.decode_live): 8 kHz mono
    16-bit samples."""
    out = os.path.join(work, f"direct-{hashlib.sha256(clip).hexdigest()[:12]}.wav")
    gale_voice.decode_live(clip, out)
    try:
        with wave.open(out, "rb") as w:
            return w.readframes(w.getnframes())
    finally:
        os.remove(out)


# ---- the pass ------------------------------------------------------------------------------------------------------

def label_problems(profile, reception):
    """What is wrong with the far core's reception of a profile's clip (get's reception, docs/api.md "reception"):
    [] when it names the profile's burst."""
    want = PROFILES[profile]["heard"]
    if not isinstance(reception, dict):
        return ["the far core gives no reception for the decoded clip"]
    bad = []
    if reception.get("mode") != want:
        bad.append(f"heard as {reception.get('mode') or 'no mode'}, not {want}")
    voice = reception.get("voice")
    got = voice.get("profile") if isinstance(voice, dict) else None
    if got != profile:
        bad.append(f"the reception names voice profile {got or 'none'}, not {profile}")
    return bad


def pcm_problems(far, expected):
    """[] when the far core's speech is the direct decode, sample for sample; else what differs."""
    if far is None:
        return ["the far core gave no speech for the decoded clip"]
    if far == expected:
        return []
    n = min(len(far), len(expected)) // 2
    first = next((i for i in range(n) if far[2 * i:2 * i + 2] != expected[2 * i:2 * i + 2]), n)
    return [f"the far speech differs from a direct decode of the clip sent: {len(far) // 2} samples against "
            f"{len(expected) // 2}, first difference at sample {first}"]


def verdict(profile, reception, far, expected):
    """(True, []) when the case passes; else (False, the reasons)."""
    bad = label_problems(profile, reception) + pcm_problems(far, expected)
    return not bad, bad


def undecode_text(text):
    """The bytes of a modem decode from its in-box body (core.cpp decode_text: printable ASCII as is, backslash as
    \\\\, tab and CR as \\t and \\r, newline as is, every other byte as \\xHH)."""
    out, i = bytearray(), 0
    while i < len(text):
        ch = text[i]
        if ch == "\\" and i + 1 < len(text):
            nxt = text[i + 1]
            if nxt == "\\":
                out.append(0x5C)
                i += 2
                continue
            if nxt in "tr":
                out.append(9 if nxt == "t" else 13)
                i += 2
                continue
            if nxt == "x" and i + 3 < len(text):
                out.append(int(text[i + 2:i + 4], 16))
                i += 4
                continue
        out.append(ord(ch))
        i += 1
    return bytes(out)


BYTE_DIFFS_SHOWN = 16     # the first differences a report lists; the count is always whole


def byte_diffs(sent, got):
    """[(offset, sent byte, got byte)] where the two differ, over their common length."""
    return [(i, a, b) for i, (a, b) in enumerate(zip(sent, got)) if a != b]


def diff_words(sent, got):
    """The byte differences of the far clip against the clip sent, in words (no content, only offsets and values)."""
    d = byte_diffs(sent, got)
    if not d and len(sent) == len(got):
        return "the far clip is the clip sent, byte for byte"
    shown = ", ".join(f"offset {i}: sent 0x{a:02X}, got 0x{b:02X}" for i, a, b in d[:BYTE_DIFFS_SHOWN])
    more = f" (and {len(d) - BYTE_DIFFS_SHOWN} more)" if len(d) > BYTE_DIFFS_SHOWN else ""
    size = "" if len(sent) == len(got) else f"; {len(got)} bytes against {len(sent)} sent"
    return f"the far clip differs from the clip sent in {len(d)} byte{'s' if len(d) != 1 else ''}" + \
        (f": {shown}{more}" if d else "") + size


def air_verdict(profile, reception, far, expected, sent, got):
    """The on-air pass (#164): (ok, reasons, notes). The far clip arrived (got is its bytes, None when they could not
    be read), its reception names the profile's burst, and the far core decoded its speech. notes: its byte
    differences against the clip sent. With the same bytes the far speech must be the direct decode, sample for
    sample (pcm_problems); with other bytes the air changed them and only the decode is judged."""
    bad = label_problems(profile, reception)
    notes = []
    if not far:
        bad.append("the far core decoded no speech from the clip it got")
    if got is None:
        notes.append("the far clip's bytes could not be read to compare")
    else:
        notes.append(diff_words(sent, got))
        if got == sent and far:
            bad += pcm_problems(far, expected)
    return not bad, bad, notes


def far_speech(ask, clip_id, busy_tries=10, sleep=time.sleep):
    """The far core's whole speech for clip_id (voice_audio, chunk by chunk), or None when it gives none. ask: a
    line API call. A decoder the far controller says is busy (the kiosk playing it) is asked again."""
    pcm, start = bytearray(), 0
    while True:
        for _ in range(busy_tries):
            r = ask({"cmd": "voice_audio", "id": clip_id, "from_sample": str(start), "max_samples": "16000"})
            if r.get("ok") or "busy" not in str(r.get("error", "")):
                break
            sleep(0.5)
        if not r.get("ok") or r.get("rate") != 8000 or r.get("channels") != 1:
            return None
        try:
            chunk = base64.b64decode(r.get("pcm") or "", validate=True)
        except ValueError:
            return None
        if r.get("next_sample") != start + len(chunk) // 2:
            return None
        pcm.extend(chunk)
        if r.get("done"):
            return bytes(pcm)
        if not chunk:
            return None
        start = r["next_sample"]


def judge_far(ask, case, sent, expected):
    """The on-air verdict (air_verdict) of a case's far clip: case["received"], the id the walk found it under (its
    clip of the send, #164), read from the far core by ask (a line API call). sent: the clip's bytes; expected: their
    direct decode."""
    clip_id = case.get("received") or decoded_id(sent)
    got = ask({"cmd": "get", "id": clip_id})
    rows = got.get("messages") if got.get("ok") else None
    body = rows[0].get("body") if isinstance(rows, list) and rows and isinstance(rows[0], dict) else None
    clip = undecode_text(body) if isinstance(body, str) else None
    far = far_speech(ask, clip_id)
    return air_verdict(case["profile"], got.get("reception") if got.get("ok") else None, far, expected, sent, clip)


def profiles_of(services_reply, service):
    """The voice profiles a core's services_list enables for service, in ORDER (Codec2 700C only where the service
    also offers 1200S, as COMPOSE offers it)."""
    row = next((x for x in services_reply.get("services") or []
                if isinstance(x, dict) and (x.get("service") or x.get("world")) == service), None)
    if not row:
        return []
    modes, payload = row.get("voice_modes") or [], row.get("payload_modes") or []
    return [p for p in ORDER if p in modes and (p != "codec2-700c" or "1200S" in payload)]


def plan_cases(enabled, pair=PAIR):
    """(cases, failures). enabled: {station: [profile]}. A case per direction (pair[0] to pair[1], then back) and per
    profile both stations enable; a profile only one enables is a failure line, never sent."""
    a, b = pair
    both = [p for p in ORDER if p in enabled[a] and p in enabled[b]]
    fails = [f"{PROFILES[p]['name']}: enabled at {x}, not at {y}" for p in ORDER for x, y in ((a, b), (b, a))
             if p in enabled[x] and p not in enabled[y]]
    cases = [{"direction": d, "from": s, "to": r, "profile": p} for d, (s, r) in enumerate(((a, b), (b, a)))
             for p in both]
    return cases, fails


def step_line(value):
    """The menu's step line for this step's exit (scripts/test-menu.sh c_voice reads the same words)."""
    return {0: "exit 0", 1: "exit 1", 2: "refused (exit 2)", 3: "driver error (exit 3)"}.get(value, f"exit {value}")


# ---- the walk ------------------------------------------------------------------------------------------------------

def melpe_library(work, given=None):
    """The MELPe streaming library gale_voice uses: given, else GALE_MELPE_STREAM, else the one beside gale_voice,
    else built from third_party/melpe into work. Its path, or None when there is no library and no third_party/melpe
    (MELPe not installed: MARS members side-load it, Alex 2026-12-05)."""
    # Public station walks never load a private codec, even if installed.
    if os.environ.get("MARSCOM_PRIVATE_VOICE") != "1":
        return None
    for p in (given, os.environ.get("GALE_MELPE_STREAM"), os.path.join(HERE, "libgale_melpe_stream.so")):
        if p and os.path.isfile(p):
            return os.path.abspath(p)
    if not os.path.isfile(os.path.join(REPO, "third_party", "melpe", "CMakeLists.txt")):
        return None
    build = os.path.join(work, "melpe-build")
    log = os.path.join(work, "melpe-build.log")
    with open(log, "w") as fh:
        for argv in (["cmake", "-S", os.path.join(REPO, "third_party", "melpe"), "-B", build, "-DCMAKE_BUILD_TYPE=Release"],
                     ["cmake", "--build", build, "--target", "gale_melpe_stream", "-j", str(os.cpu_count() or 1)]):
            if subprocess.run(argv, stdout=fh, stderr=subprocess.STDOUT, timeout=600).returncode != 0:
                raise RuntimeError("the MELPe streaming library did not build from third_party/melpe")
    path = os.path.join(build, "libgale_melpe_stream.so")
    if not os.path.isfile(path):
        raise RuntimeError("the MELPe build made no libgale_melpe_stream.so")
    return path


# gale_voice.decoder_problem's words for a MELPe profile whose streaming library is not there
MELPE_ABSENT = "MELPe streaming library not found or unreadable"


def melpe_missing(library, statuses):
    """Where MELPe is not installed: this host when it has no streaming library (library None), and each station whose
    controller's status reports the library missing for a MELPe profile (voice_decoders). Empty: the MELPe legs run."""
    where = [] if library else ["this host"]
    for st, status in statuses.items():
        if any(p.startswith("melpe-") and why == MELPE_ABSENT for p, why in (status.get("voice_decoders") or {}).items()):
            where.append(st)
    return where


def run_spec(env, web, rundir, timeout_s=PW_TIMEOUT_S):
    """voice.spec.ts's T3 voice test; (its exit code or None when it ran out of time, its log)."""
    import agent_walk as aw
    log = os.path.join(rundir, "playwright-voice.log")
    if not os.path.isdir(os.path.join(web, "node_modules")):
        code, text = aw._run_group(aw.T0_NPM_CI[1], web, timeout=NPM_CI_S)
        with open(os.path.join(rundir, "npm-ci.log"), "w", encoding="utf-8") as f:
            f.write(aw.mask(text))
        if code != 0:
            raise RuntimeError(f"gale-web has no node_modules, and npm ci exited {code}")
    argv = ["npx", "playwright", "test", "-c", "playwright.roundtrip.config.ts", "--grep", VOICE_TEST,
            "--timeout", str(timeout_s * 1000)]
    with open(log, "w", encoding="utf-8") as fh:
        try:
            code = subprocess.run(argv, cwd=web, env=env, stdin=subprocess.DEVNULL, stdout=fh, stderr=subprocess.STDOUT,
                                  timeout=timeout_s + 120).returncode
        except subprocess.TimeoutExpired:
            code = None
    return code, log


def no_decode(r):
    """True when r (the walk's result for a case) is a no-decode: the send went and was sent locally, then the far core
    never had a clip for it (no later step ran, no clip was found)."""
    steps = r.get("steps") or []
    return not (r.get("ok") or r.get("received") is not None or len(steps) != 3
                or not all(isinstance(x, dict) for x in steps)
                or not (steps[0].get("ok") is True and steps[1].get("ok") is True and steps[2].get("ok") is False)
                or steps[2].get("name") != NO_DECODE_STEP or NO_DECODE_ERROR not in str(steps[2].get("error")))


def link_misses(cases, result, watches):
    """Judge each no-decode against its planned clip and its own walk window."""
    by_key = {(r.get("direction"), r.get("profile")): r for r in (result or {}).get("cases") or [] if isinstance(r, dict)}
    found = {}
    for c in cases:
        r = by_key.get((c["direction"], c["profile"]))
        if r is None or not no_decode(r):
            continue
        what = f"{PROFILES[c['profile']]['name']}: the far core has no decoded clip"
        got, reason = watches[c["direction"]].judge_clip(what, c["decoded"][4:], r.get("sent_ms"), r.get("end_ms"))
        if got:
            found[(c["direction"], c["profile"])] = got
        else:
            r["link_error"] = reason
    return found


def spec_code_explained(code, cases, result, misses=None):
    """True when the spec's non-zero exit is only its own count of failed cases (voice.spec.ts ends T3 with
    expect(failed cases).toEqual([]), after the result is saved) and every failed case is a link quality no-decode: exit
    1, a result, at least one failed case, none of them anything else."""
    if code != 1 or not isinstance(result, dict):
        return False
    misses = {} if misses is None else misses
    by_key = {(r.get("direction"), r.get("profile")): r for r in result.get("cases") or [] if isinstance(r, dict)}
    failed = [c for c in cases if by_key.get((c["direction"], c["profile"]), {}).get("ok") is not True]
    return bool(failed) and all(c["direction"] is not None and (c["direction"], c["profile"]) in by_key
                                and (c["direction"], c["profile"]) in misses for c in failed)


def report(cases, result, check, out, misses=None):
    """Each case's walk steps (the spec's result) and its pass, as PASS, FAIL and MEASURED lines. check(case): the
    verdict's (ok, reasons) or (ok, reasons, notes) for a case whose clip reached the far core; the case carries the
    walk's `received`, the far core's id for the clip it got. misses: link_misses' lines. 0 when every case passed, else 1."""
    rc = 0
    misses = {} if misses is None else misses
    by_key = {(r.get("direction"), r.get("profile")): r for r in (result or {}).get("cases") or [] if isinstance(r, dict)}
    for c in cases:
        name, way = PROFILES[c["profile"]]["name"], f"{c['from']} to {c['to']}"
        r = by_key.get((c["direction"], c["profile"]))
        if r is None:
            out(f"FAIL {way}: {name}: the walk gave no result for it")
            rc = 1
            continue
        miss = misses.get((c["direction"], c["profile"]))
        if miss:
            for s in r["steps"][:2]:
                out(f"PASS {way}: {name}: {s.get('name')}{': ' + s['note'] if s.get('note') else ''}")
            mode_table.voice(c, PROFILES, False, miss=miss)
            out(miss)
            continue
        for s in r.get("steps") or []:
            words = f"{s.get('name')}{': ' + s['note'] if s.get('note') else ''}{': ' + s['error'] if s.get('error') else ''}"
            if s.get("name") == NO_DECODE_STEP and no_decode(r):
                words += f"; {r.get('link_error', 'missing link evidence for this send')}"
            out(f"{'PASS' if s.get('ok') else 'FAIL'} {way}: {name}: {words}")
        error = next((s.get("error") or s.get("name") for s in r.get("steps") or [] if not s.get("ok")), None)
        if error and r.get("link_error"):
            error += "; " + r["link_error"]
        ok = bool(r.get("ok"))
        if not ok:
            rc = 1
        if r.get("ready_ms") is not None:
            out(f"MEASURED {way}: {name}: y on the send question to the far core's playback-ready: {r['ready_ms']} ms")
            got = check(dict(c, received=r.get("received")))
            decoded, bad, notes = got if len(got) == 3 else (*got, [])
            ok = ok and decoded
            error = error or "; ".join(bad)
            for n in notes:
                out(f"MEASURED {way}: {name}: {n}")
            for b in bad:
                out(f"FAIL {way}: {name}: {b}")
            if ok and not notes:
                out(f"PASS {way}: {name}: the far speech is the direct decode of the clip sent, sample for sample, "
                    f"heard as {PROFILES[c['profile']]['heard']} ({c['profile']})")
            elif ok:
                out(f"PASS {way}: {name}: the clip arrived as {r.get('received')}, its speech decoded and played, "
                    f"heard as {PROFILES[c['profile']]['heard']} ({c['profile']})")
            else:
                rc = 1
            if ok and (c["from"], c["to"], c["profile"]) in KNOWN_LINK_FAILS:
                out(f"PASS {way}: {name}: known link quality fail #{KNOWN_LINK_FAILS[(c['from'], c['to'], c['profile'])]} "
                    f"did not occur this run: it can be retested and closed")
        mode_table.voice(c, PROFILES, ok, error or "voice check failed")
    return rc


def go_home(ios, out):
    """Both kiosks home (MAIN), as T3's RESTORE leaves them; a kiosk that does not go is said, never raised."""
    import agent_walk as aw
    for st in PAIR:
        try:
            aw.kiosk_home(ios[st], out=lambda s: None)
        except Exception as e:  # noqa: BLE001 - reported, never raised past the walk
            out(f"{st}: the kiosk did not go home: {type(e).__name__}: {aw.mask(str(e))[:200]}")


def walk(clips, ios, addrs, service, scratch, out=print, web=None, rundir=None, melpe=None):
    """Steps 2 to 6; the exit code. ios: {station: StationIO}; addrs: {station: its address in service}."""
    import agent_walk as aw
    web = web or aw.GALE_WEB
    enabled = {}
    for st in PAIR:
        r = ios[st].api({"cmd": "services_list"})
        if r.get("ok") is not True:
            raise aw.DriverError(f"{st}: services_list did not answer ok")
        enabled[st] = profiles_of(r, service)
        out(f"{st}: voice profiles enabled in {service}: {', '.join(enabled[st]) or 'none'}")
    cases, fails = plan_cases(enabled)
    cases = [c for c in cases if mode_table.selected(c["profile"], c["from"])]
    for f in fails:
        out(f"FAIL {f}")
    if not cases:
        if fails:
            return 1
        raise Refused(f"no voice profile is enabled in {service} at either station (radio.voice_modes)")
    if any(c["profile"].startswith("melpe-") for c in cases):
        library = melpe_library(scratch, melpe)
        missing = melpe_missing(library, {st: ios[st].ctl_status() for st in PAIR})
        if missing:
            for p in dict.fromkeys(c["profile"] for c in cases if c["profile"].startswith("melpe-")):
                out(f"SKIP {PROFILES[p]['name']}: MELPe not installed: skipped (no MELPe streaming library on "
                    f"{', '.join(missing)})")
            cases = [c for c in cases if not c["profile"].startswith("melpe-")]
        else:
            os.environ["GALE_MELPE_STREAM"] = library
    rc = 1 if fails else 0
    if not cases:
        return rc

    def held(clip_id):
        return any(ios[st].api({"cmd": "get", "id": clip_id}).get("ok") is True for st in PAIR)

    for n, source in enumerate(clips, 1):
        work = tempfile.mkdtemp(prefix=f"clip{n}-", dir=scratch)
        plan, expected = [], {}
        for p in dict.fromkeys(c["profile"] for c in cases):
            data, path, pad, seconds, trimmed = fresh_clip(source, p, work, held)
            expected[p] = (data, direct_pcm(data, work))   # the direct decode of the clip sent, trimmed as sent
            out(used_words(p, seconds, trimmed))
            out(f"{PROFILES[p]['name']}: the clip encoded, {len(data)} bytes, about "
                f"{air_seconds(p, len(data)):.1f} s on the air" + (f", {pad} frames of silence added so it is new to "
                                                                    f"both stations" if pad else ""))
            for c in cases:
                if c["profile"] == p:
                    # on the air the far clip is found by its send (#164), not by decoded alone
                    plan.append(dict(c, name=PROFILES[p]["name"], mode=PROFILES[p]["send"], clip=path,
                                     decoded=decoded_id(data), match="message", service=service))
        plan.sort(key=lambda c: (c["direction"], ORDER.index(c["profile"])))
        run = os.path.join(rundir or scratch, f"walk-{n}")
        os.makedirs(run, exist_ok=True)
        plan_path = os.path.join(work, "plan.json")
        with open(plan_path, "w") as f:
            json.dump({"cases": plan}, f)
        names = {}
        for st in PAIR:
            ios[st].open()
            names[st] = str(ios[st].api({"cmd": "status"}).get("station") or "")
            if not names[st]:
                raise aw.DriverError(f"{st}: the core's status names no station call")
        env = aw.t3_env(ios, names, service, run, addrs, pair=PAIR)
        env.update(GALE_RT_VOICE_PLAN=plan_path, GALE_RT_OUT=os.path.join(run, "roundtrip"))
        out(f"== {which_words(len(clips), 1) if len(clips) == 1 else f'source clip {n} of {len(clips)}'}: "
            f"{len(plan)} sends, both ways, through both kiosks")
        watches = {d: lq.Watch(s_, r_).begin() for d, (s_, r_) in enumerate((PAIR, PAIR[::-1]))}
        try:
            code, log = run_spec(env, web, run)
        finally:
            go_home(ios, out)
        try:
            with open(os.path.join(run, "roundtrip", f"{RESULT}.json"), encoding="utf-8") as f:
                result = json.load(f)
        except (OSError, ValueError):
            result = None

        def check(c):
            return judge_far(ios[c["to"]].api, c, *expected[c["profile"]])
        misses = link_misses(plan, result, watches)
        one = report(cases, result, check, out, misses)
        if result is None or (code != 0 and not spec_code_explained(code, cases, result, misses)):
            out(f"FAIL the walk: {'it did not end in time' if code is None else f'exit {code}'} (log: {log})")
            one = 1
        rc = rc or one
        aw.mask_tree(run)
    return rc


def main(argv=None):
    import station_read
    import agent_walk as aw
    import fresh_station
    ap = argparse.ArgumentParser(prog="voice_leg", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--clips", default=CLIPS, help="the folder of source WAVs (default: %(default)s)")
    ap.add_argument("--all", action="store_true", help="send every WAV there, not only the newest")
    ap.add_argument("--bare-from", default=fresh_station.DEFAULT_BARE)
    ap.add_argument("--melpe-library", help="a built libgale_melpe_stream.so (default: built from third_party/melpe)")
    a = ap.parse_args(argv)
    try:
        clips = pick_clips(a.clips, a.all)
    except Refused as e:
        print(f"refused: {e}")
        return 2
    print(which_words(len(find_clips(a.clips)), len(clips)))
    try:
        env = fresh_station.t2_env(fresh_station.read_bare(a.bare_from))
    except fresh_station.Refused as e:
        print(f"refused: {e}")
        return 2
    addrs = {st: env.get(f"GALE_RT_{st.upper()}_ADDR") for st in PAIR}
    if not all(addrs.values()):
        print(f"refused: no address for {', '.join(st for st, v in addrs.items() if not v)} in the bare files' T2 env")
        return 2
    aw.learn_values([v for k, v in env.items() if k.endswith("_ADDR") and v])
    out = lambda s: print(aw.mask(str(s)))  # noqa: E731
    utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    base = os.path.join(REPO, "local", "voice-leg", utc)
    os.makedirs(base, exist_ok=True)
    # the run's scratch: the clips encoded and their direct decodes, deleted at the end (never under /tmp)
    scratch_root = os.environ.get("CLAUDE_JOB_DIR")
    scratch_root = os.path.join(scratch_root, "tmp") if scratch_root else base
    os.makedirs(scratch_root, exist_ok=True)
    scratch = tempfile.mkdtemp(prefix="voice-scratch-", dir=scratch_root)
    ios = {}
    rc = 3
    try:
        for st in PAIR:
            d = os.path.join(base, st)
            os.makedirs(d, exist_ok=True)
            # ctl: the controller's status says whether MELPe is installed (melpe_missing)
            ios[st] = aw.StationIO(st, d, ctl=True, **station_read.install_of(aw, st))
        service = env.get("GALE_RT_SERVICE") or aw.rt_service(ios, {})
        out(f"== Stage 7 voice: {PAIR[0]} to {PAIR[1]}, then back, in {service}, walked on both kiosks")
        rc = walk(clips, ios, addrs, service, scratch, out=out, rundir=base, melpe=a.melpe_library)
    except Refused as e:
        out(f"refused: {e}")
        rc = 2
    except aw._NoService as e:
        out(f"refused: {e}")
        rc = 2
    except (aw.DriverError, OSError, RuntimeError, ValueError, subprocess.SubprocessError, gale_voice.Failed) as e:
        out(f"driver error: {type(e).__name__}: {e}")
        rc = 3
    finally:
        for io in ios.values():
            io.close()
        shutil.rmtree(scratch, ignore_errors=True)
    out(f"the station voice step: {step_line(rc)}")
    return rc


if __name__ == "__main__":
    import leg_stop
    leg_stop.install()
    import agent_walk
    with mode_table.recording(agent_walk.mask):
        sys.exit(main())
