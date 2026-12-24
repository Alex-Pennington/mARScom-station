#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Run every modem detector on a closed capture and write its verdict beside it.

ale-engine --on-capture runs this on munin as each capture closes (integration plan,
stage 2: "verdicts on munin, at once"). For CAPTURE.wav (8 kHz channel audio) with its
CAPTURE.json sidecar it writes CAPTURE.modems.json:

  {"capture": "<name>.wav", "offset_hz": F, "offset_source": "argument|ale|none",
   "verdicts": [{"waveform": "110A"|"110D", "mode", "start_s", "end_s", "offset_hz",
                 "quality_db", "eom", "bytes", "success",
                 "payload_file", "payload_bytes", "sha256", "payload_kind"}, ...],
   "m110a": {preambles, decoded, exit}, "m110d": {acquired, messages, exit},
   "programs": {...}, "voice": {"coder": bool, "note"}, "elapsed_s": T}

one verdict per burst found (interface 3 of the plan). Every verdict has "result" and "why"
(plain words, one line) and "content": {"verdict": the result word, "why"}, as gale-rx's
listing has it; on a burst the content check ran on, "content" also keeps that check's
whole record under "check". Each burst decoded with success has
its payload written beside the capture as CAPTURE.m110a.N.bin or CAPTURE.m110d.N.bin (N the
burst's 1-based index among that waveform's bursts in the capture; tmp file and rename),
named in its verdict with its size and sha256, before CAPTURE.modems.json is written.
The payload is the user data bytes the modem delivers after its framing ("user data"); for
the Harris voice modes (600H, 1200H, 2400V) it is the vocoder bits between the 54-bit Harris
header and the 108-bit trailer, LSB first, packed into bytes with the last one zero-filled
("harris vocoder", "payload_bits" gives the count). A Harris stream without the header is
written whole ("harris stream, no header"). The carrier offset F is the one ALE
measured on the channel (the sidecar's "ale_offset_hz", written by ale-engine from the last
ALE word heard there), unless --offset-hz gives one. The modems capture only a few tens of
Hz: m110a_rx is told the dial sits F Hz up; for m110d_rx, which has no offset option, the
audio is shifted down by F first.

  110A  tools/m110a_check.py (m110a_rx over the whole file, MELPe audio by mode); it also
        writes CAPTURE.m110a.json as before.
        Each decoded 110A burst gets the content check (tools/content_check.py, the one
        gale-rx runs on the FT-897D's recordings) over the copy m110a_rx decoded (the
        capture, or its m110a_check piece): "real" is true only when it verified every byte,
        and "result" and "why" are its words (content_check.burst_result: real, UNVERIFIED,
        content wrong, no decode). The check needs reencode_check.py and modem_tx_wav beside
        m110a_rx; without them every decoded 110A burst is UNVERIFIED. A "content wrong"
        burst's payload is written and kept, never listed: no payload_file, and "withheld"
        ({payload_bytes, why}) instead, as gale-rx's listing has it. So is a payload of 5066
        D_PDUs (it starts with the D_PDU sync): the link's node took it live, never the core.
  110D  m110d_rx --stream over the (shifted) WAV. The same report parser and complete
        payload checks as the recording worker. Each acquired burst gets its own verdict.
  110B Appendix C  appc_rx (third_party/m110b-appc) as gale-rx runs it, through gale-rx's
        own functions (appc_lines, appc_result, appc_in_pieces): one verdict per burst,
        waveform "110B-AppC", success only for a burst appc_rx calls clean whose payload
        was written (CAPTURE.appc.N.bin); "appc" at the top is gale-rx's appc record
        without the bursts. appc_rx is $GALE_APPC_RX, else appc_rx beside m110a_rx.
  110D and Appendix C: a decoded burst gets the modem's re-encode check
        (content_check.serial_content_check over test/rx/reencode_serial.py), in the same words.
        It needs reencode_serial.py and the waveform's transmitter (m110d_tx beside m110d_rx,
        appc_tx beside appc_rx); without them the burst is UNVERIFIED. A "content wrong" payload
        is withheld as 110A's is.

Every burst found also goes to the RX event log (tools/rx_events.py, docs/rx-events.md): a
"decoded" line, or a "failed" line with why, and for each decoded 110A burst (110D and Appendix
C: each one the check ran on) a "checked" line with the content check's result. src "capture"; stream "rsp2:LABEL:WINDOW" (LABEL from
--stream-label or $GALE_RX_STREAM_LABEL, default "scan"; WINDOW the sidecar's channel index);
ref the capture's UTC start and the burst. The lines are written only with --events or
GALE_RX_EVENTS=1 (scripts/install_scan_unit.sh sets it in the station's ale-engine unit, whose hook this is), so a test run in a
checkout never adds lines to that checkout's local/ fallback. A failed event write is said on
stderr and never fails the verdict.

  modem_verdict.py [--offset-hz F] [--m110a PATH] [--m110d PATH] [--appc PATH] CAPTURE.wav ...
  modem_verdict.py --pending DIR [--max-age-h H]   every capture in DIR without a verdict

--pending catches up captures that closed while nothing ran the hook (an engine stop), in
DIR and in DIR/jobs (verdict jobs), leaving those the engine has queued (.STEM.pending);
with --marked, those too (no engine with a hook runs: an earlier run's marks), each mark
cleared once its verdict is written.
A detector that is not installed is reported in the verdict file ("missing") and the
others still run. The MELPe reference coder is a private tool and is not installed on
munin: there the 110A and 110D bits and modes are the verdict, each 110A verdict's "voice"
says the audio was not decoded, and "voice" at the top says why. Exit 0 when every verdict file was written, 1 otherwise.
"""
import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import numpy as np
from scipy.io import wavfile
from scipy.signal import hilbert

sys.path.insert(0, str(Path(__file__).resolve().parent))
import m110a_check  # noqa: E402
import content_check  # noqa: E402
import gale_rx  # noqa: E402  (its Appendix C functions; importing it opens, reads and starts nothing)
import rx_events  # noqa: E402

LIB = Path(os.path.expanduser("~/.local/lib/greybeard-ale"))
M110A = os.environ.get("GALE_M110A_RX", m110a_check.RX)
M110D = os.environ.get("GALE_M110D_RX", str(LIB / "m110a-build" / "bin" / "m110d_rx"))
APPC = os.environ.get("GALE_APPC_RX", os.path.join(os.path.dirname(M110A), "appc_rx"))
APPC_WAVEFORM = "110B-AppC"
CAPTURE_TIME = re.compile(r"^(\d{8}T\d{6}Z)")


def shift_audio(x, hz, rate=8000):
    """Real audio x with every component moved by hz (SSB shift), as int16."""
    if not hz:
        return np.asarray(x, dtype="<i2")
    z = hilbert(np.asarray(x, dtype=float))
    y = np.real(z * np.exp(2j * np.pi * hz * np.arange(len(z)) / rate))
    return np.clip(np.round(y), -32768, 32767).astype("<i2")


def run_m110a(rx, wav, offset_hz=0.0):
    """m110a_check over the capture; its result dict (CAPTURE.m110a.json is written too)."""
    return m110a_check.check(rx, str(wav), offset_hz)


def run_m110d(rx, wav, offset_hz=0.0):
    """Feed the complete capture through the streaming decoder, including its EOF flush."""
    with tempfile.TemporaryDirectory() as d:
        path = wav
        if offset_hz:
            sr, x = wavfile.read(wav)
            path = os.path.join(d, "shifted.wav")
            wavfile.write(path, sr, shift_audio(x, -offset_hz, sr))
        with open(path, "rb") as audio:
            p = subprocess.run(gale_rx.m110d_offline_args(rx), stdin=audio, capture_output=True,
                               text=True, timeout=1800)
    if p.returncode:
        raise ValueError(f"m110d_rx --stream exited {p.returncode}")
    return gale_rx.m110d_reports(p.stdout)


def num(v, f=float):
    try:
        return f(v)
    except (TypeError, ValueError):
        return None


def harris_vocoder(data):
    """A Harris voice stream's bytes -> (vocoder bits between header and trailer, packed LSB
    first, bit count), or None when the stream does not open with the Harris header."""
    bits = np.unpackbits(np.frombuffer(data, dtype=np.uint8), bitorder="little")
    h = np.frombuffer(m110a_check.HARRIS_HEADER.encode(), dtype=np.uint8) - ord("0")
    if len(bits) <= len(h) + m110a_check.HARRIS_TRAILER_BITS or not np.array_equal(bits[:len(h)], h):
        return None
    v = bits[len(h):len(bits) - m110a_check.HARRIS_TRAILER_BITS]
    return np.packbits(v, bitorder="little").tobytes(), len(v)


def payload_110a(m):
    """(bytes, kind, bits or None) of a decoded 110A message, or None."""
    if not m.get("success") or not m.get("hex"):
        return None
    data = bytes.fromhex(m["hex"])
    if m.get("mode") in m110a_check.HARRIS_MODES:
        v = harris_vocoder(data)
        if v is None:
            return data, "harris stream, no header", None
        return v[0], "harris vocoder", v[1]
    return data, "user data", None


def m110a_copy(start_s, secs):
    """[a0, end) s of the copy m110a_check decoded a message starting at start_s from: the
    capture, or the first of its CHUNK_S pieces (OVERLAP_S apart) that holds that start, since
    m110a_check keeps a message from the first piece that gives it."""
    step = m110a_check.CHUNK_S - m110a_check.OVERLAP_S
    k = 0 if start_s < m110a_check.CHUNK_S else int((start_s - m110a_check.CHUNK_S) // step) + 1
    a0 = float(k * step)
    return a0, min(secs, a0 + m110a_check.CHUNK_S)


def verdicts_110a(res, off, x=None, rx=None, sr=8000):
    """One verdict per message; with the audio x and the m110a_rx that decoded it, each decoded
    message's bytes go through the content check over the copy m110a_rx decoded."""
    out, cache = [], {}
    conf = {"bin-dir": os.path.dirname(os.path.abspath(rx))} if rx else None
    for m in res.get("messages", []):
        v = {"waveform": "110A", "mode": m.get("mode"), "start_s": m.get("start_s"), "end_s": m.get("end_s"),
             "offset_hz": off, "quality_db": m.get("quality_db"), "eom": m.get("eom"),
             "bytes": m.get("bytes", 0), "success": m.get("success", 0), "voice": m.get("voice"),
             "_payload": payload_110a(m)}
        content = None
        if m.get("success") and m.get("hex") and x is not None and conf and isinstance(m.get("start_s"), float):
            try:
                data = bytes.fromhex(m["hex"])
            except ValueError:
                data = None
            if data:
                a0, end = m110a_copy(m["start_s"], len(x) / sr)
                rec = {"start_s": m["start_s"], "mode": m.get("mode"), "offset_hz": off}
                content = content_check.content_check(conf, x, rec, data, a0, end, cache, sr)
        if not v["success"]:
            v["result"] = content_check.NO_DECODE
            v["why"] = "preamble found, not decoded" + (f": {m['err']}" if m.get("err") else "")
        elif content is None:
            v["real"] = False
            v["result"], v["why"] = content_check.UNVERIFIED, "content check not run: no payload bytes to check"
        else:
            v["real"] = content_check.is_real(content)
            v["result"], v["why"] = content_check.burst_result(1, content)
        if content is not None:
            v["_check"] = content
        out.append(v)
    return out


def serial_conf(rx):
    """Where the 110D and Appendix C check's files are: beside the receiver that decoded."""
    return {"bin-dir": os.path.dirname(os.path.abspath(rx))}


def verdicts_110d(kv, off, secs, x=None, rx=None, sr=8000):
    """One verdict per acquired burst; with the audio x and the m110d_rx that decoded it, a
    decoded burst's bytes go through the content check."""
    if kv.get("acquired") != "1":
        return []
    data, why = gale_rx.m110d_payload(kv)
    v = {"waveform": "110D", "mode": f"WID{kv.get('wid')} {kv.get('interleaver')}",
         "start_s": num(kv.get("stream_start_s", kv.get("acq_time_s"))),
         "end_s": num(kv.get("stream_end_s", secs)),
         "offset_hz": off + (num(kv.get("freq_offset_hz")) or 0.0),
         "quality_db": num(kv.get("eq_snr_db")), "eom": num(kv.get("eom"), int),
         "bytes": num(kv.get("bytes"), int) or 0, "success": int(data is not None),
         "_payload": (data, "user data", None) if data else None}
    content = None
    if data and x is not None and rx:
        rec = {k: v[k] for k in ("mode", "start_s", "end_s", "offset_hz", "eom")}
        content = gale_rx.serial_check(serial_conf(rx), x, "110D", rec, data, sr)
    v["result"], v["why"] = content_check.burst_result(v["success"], content)
    if why:
        v["why"] = why
    if content is not None:
        v["real"] = content_check.is_real(content)
        v["_check"] = content
    return [v]


def run_appc(rx, wav, x, secs, sr=8000):
    """appc_rx over the capture as gale-rx runs it, through gale-rx's functions: the whole file,
    or pieces when it is longer than gale-rx's appc-piece-s. Its files go to a private
    directory beside the capture, removed after. Each received burst's payload is written as
    CAPTURE.appc.N.bin (tmp file and rename). Returns gale-rx's appc record."""
    import shutil
    n = [0]

    def keep(kind, data):
        n[0] += 1
        dst = wav.with_suffix(f".appc.{n[0]}.bin")
        tmp = dst.with_name("." + dst.name + ".tmp")
        tmp.write_bytes(data)
        os.replace(tmp, dst)
        return {"payload_file": dst.name, "payload_bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(),
                "payload_kind": "user data"}

    work = tempfile.mkdtemp(prefix=".appc-", dir=wav.parent)
    try:
        os.chmod(work, 0o700)
        wav8 = os.path.join(work, "capture.wav")
        piece_s = float(gale_rx.DEFAULTS["appc-piece-s"])
        overlap_s = float(gale_rx.DEFAULTS["appc-overlap-s"])
        if secs <= piece_s:
            pd = wav8 + gale_rx.APPC_DIR_SUFFIX
            os.mkdir(pd, 0o700)
            p = subprocess.run([rx, "--out-dir", pd, str(wav)], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL, text=True, errors="replace",
                               timeout=gale_rx.PASS_TIMEOUT_S)
            recs, bad, cap = gale_rx.appc_lines(p.stdout, pd, 0.0, [])
            return gale_rx.appc_result([(0.0, secs, p.returncode, recs, bad, cap)], keep)
        runs = gale_rx.appc_in_pieces(rx, wav8, x, [], time.monotonic(), piece_s, overlap_s, sr)
        return {**gale_rx.appc_result(runs, keep), "pieces": len(runs), "piece_s": piece_s, "overlap_s": overlap_s}
    finally:
        shutil.rmtree(work, ignore_errors=True)


def verdicts_appc(res, off, wav=None, x=None, rx=None, sr=8000):
    """One verdict per burst; with the capture, its audio x and the appc_rx that decoded it, a
    received burst's payload goes through the content check. A "content wrong" one stays beside
    the capture and is not listed, as write_payloads does for 110A."""
    out = []
    for b in res.get("bursts", []):
        snr = b.get("block_snr_db")
        q = (round(sum(snr) / len(snr), 1) if isinstance(snr, list) and snr
             and all(isinstance(s, (int, float)) for s in snr) else None)
        fo = b.get("freq_offset_hz")
        # appc_rx runs on the capture as it is: its offset is already the carrier's, ALE's is not added.
        v = {"waveform": APPC_WAVEFORM, "mode": b.get("mode"), "start_s": b.get("start_s"), "end_s": b.get("end_s"),
             "offset_hz": fo if isinstance(fo, (int, float)) else off, "quality_db": q,
             "eom": b.get("eom"), "bytes": b.get("payload_bytes") or 0, "success": int(b.get("received") is True)}
        for k in ("payload_file", "payload_bytes", "sha256", "payload_kind"):
            if k in b:
                v[k] = b[k]
        content = None
        if v["success"] and x is not None and rx and b.get("payload_file"):
            rec = {"mode": b.get("mode"), "start_s": b.get("start_s"), "end_s": b.get("end_s"),
                   "offset_hz": fo if isinstance(fo, (int, float)) else 0.0, "eom": b.get("eom"),
                   "variant": b.get("variant")}
            content = gale_rx.serial_check(serial_conf(rx), x, APPC_WAVEFORM, rec,
                                           (wav.parent / b["payload_file"]).read_bytes(), sr)
        v["result"], v["why"] = content_check.burst_result(v["success"], content)
        if content is not None:
            v["real"] = content_check.is_real(content)
            v["_check"] = content
        if v["result"] == content_check.CONTENT_WRONG:
            v["withheld"] = {"payload_bytes": v.pop("payload_bytes", None), "why": WITHHELD_WHY}
            for k in ("payload_file", "sha256", "payload_kind"):
                v.pop(k, None)
        if not v["success"]:
            v["why"] = ("not clean: " + str(b.get("end_reason") or "outside appc_rx's SNR and BER limits")
                        if not b.get("clean") else b.get("payload_note") or "payload not written")
        out.append(v)
    return out


def offset_for(wav, given):
    if given is not None:
        return given, "argument"
    side = Path(wav).with_suffix(".json")
    try:
        j = json.loads(side.read_text())
        if isinstance(j.get("ale_offset_hz"), (int, float)):
            return float(j["ale_offset_hz"]), "ale"
    except (OSError, ValueError):
        pass
    return 0.0, "none"


def verdict(wav, m110a=M110A, m110d=M110D, offset_hz=None, appc=APPC, events=None):
    t0 = time.time()
    wav = Path(wav)
    off, src = offset_for(wav, offset_hz)
    sr, x = wavfile.read(wav)
    secs = len(x) / sr
    out = {"capture": wav.name, "seconds": round(secs, 2), "offset_hz": off, "offset_source": src,
           "verdicts": [], "programs": {"m110a_rx": m110a, "m110d_rx": m110d, "appc_rx": appc}}
    if os.access(m110a, os.X_OK):
        try:
            r = run_m110a(m110a, wav, off)
            out["m110a"] = {"preambles": r["preambles"], "decoded": r["decoded"], "exit": r["exit"]}
            out["verdicts"] += verdicts_110a(r, off, x, m110a, sr)
        except (OSError, ValueError, subprocess.TimeoutExpired) as e:
            out["m110a"] = {"error": f"{type(e).__name__}: {e}"[:200]}
    else:
        out["m110a"] = {"missing": True}
    if os.access(m110d, os.X_OK):
        try:
            messages = run_m110d(m110d, wav, off)
            for msg in messages:
                out["verdicts"] += verdicts_110d(msg, off, secs, x, m110d, sr)
                msg.pop("text", None)
            out["m110d"] = {"exit": 0, "messages": messages, "max_message_s": gale_rx.M110D_OFFLINE_MAX_S,
                            "cuts": sum(m.get("stream_note") == "cut" for m in messages),
                            "acquired": sum(m["acquired"] == "1" for m in messages)}
        except (OSError, ValueError, subprocess.TimeoutExpired) as e:
            out["m110d"] = {"error": f"{type(e).__name__}: {e}"[:200]}
    else:
        out["m110d"] = {"missing": True}
    if appc and os.access(appc, os.X_OK):
        try:
            r = run_appc(appc, wav, x, secs, sr)
            out["appc"] = {k: v for k, v in r.items() if k != "bursts"}
            out["verdicts"] += verdicts_appc(r, off, wav, x, appc, sr)
        except (OSError, ValueError, subprocess.TimeoutExpired) as e:
            out["appc"] = {"error": f"{type(e).__name__}: {e}"[:200]}
    else:
        out["appc"] = {"missing": True}
    coder = os.access(m110a_check.MELPE, os.X_OK)
    out["voice"] = {"coder": coder, "note": ("110A voice decoded with the MELPe reference coder" if coder else
                                             "no MELPe reference coder on this host: 110A/110D bits and modes only, "
                                             "voice not decoded")}
    for v in out["verdicts"]:
        mark(v)
    write_payloads(wav, out["verdicts"])
    out["elapsed_s"] = round(time.time() - t0, 1)
    dst = wav.with_suffix(".modems.json")
    tmp = dst.with_name("." + dst.name + ".tmp")
    tmp.write_text(json.dumps(out, indent=1) + "\n")
    os.replace(tmp, dst)
    if events is not None:
        log_events(events, wav, out, m110a, appc)
    return out


def decoder_id(prog, commit_file):
    """program@commit, the commit read from commit_file beside the program (deploy_engine.sh
    writes MODEM_COMMIT and ALE_ENGINE_COMMIT there), else program@unknown."""
    try:
        c = (Path(prog).parent / commit_file).read_text().split()[0]
        if not re.match(r"^[0-9a-f]{6,40}$", c):
            c = "unknown"
    except (OSError, IndexError):
        c = "unknown"
    return f"{Path(prog).name}@{c}"


def capture_ref(wav):
    """The capture as the event log names it: its UTC start, never its file name (which
    carries the dial)."""
    m = CAPTURE_TIME.match(wav.stem)
    return m.group(1) if m else "capture-" + hashlib.sha256(wav.stem.encode()).hexdigest()[:12]


def stream_of(wav, label):
    try:
        w = json.loads(wav.with_suffix(".json").read_text()).get("window")
    except (OSError, ValueError, AttributeError):
        w = None
    return f"rsp2:{label}" + (f":{w}" if isinstance(w, int) and not isinstance(w, bool) and 0 <= w < 10000 else "")


def log_events(log, wav, out, m110a, appc):
    """One "decoded" or "failed" line per burst in out's verdicts, and a "checked" line for each
    decoded 110A burst. A malformed event is reported without suppressing later bursts."""
    stream = stream_of(wav, getattr(log, "stream_label", "scan"))
    ref = capture_ref(wav)
    dec = {"110A": decoder_id(m110a, "MODEM_COMMIT"), "110D": decoder_id(out["programs"]["m110d_rx"], "MODEM_COMMIT"),
           APPC_WAVEFORM: decoder_id(appc or "appc_rx", "ALE_ENGINE_COMMIT")}
    count = {}
    for v in out["verdicts"]:
        try:
            wf = v["waveform"]
            count[wf] = n = count.get(wf, 0) + 1
            eom = v.get("eom")
            # Unknown interleavers can be reported as "?". Keep the raw
            # verdict, but omit an unavailable mode from the optional field.
            mode = v.get("mode")
            if not isinstance(mode, str) or not rx_events.MODE_RE.fullmatch(mode):
                mode = None
            base = {"stream": stream, "src": "capture", "waveform": wf, "mode": mode,
                    "quality_db": v.get("quality_db"), "eom": None if eom is None else bool(eom),
                    "bytes": v.get("bytes"), "ref": f"{ref}#{wf}.{n}", "decoder": dec[wf]}
            if isinstance(v.get("sha256"), str):
                base["sha256"] = v["sha256"][:16]
            if not v.get("success"):
                log.emit(event="failed", result=content_check.NO_DECODE, why=rx_events.plain(v.get("why")), **base)
                continue
            if wf == "110A" or "blocks" in v.get("content", {}).get("check", {}):
                log.emit(event="decoded", result=content_check.UNVERIFIED,
                         why="modem quality only, before the content check", **base)
                log.emit(event="checked", result=v["result"], why=rx_events.plain(v["why"]), **base)
            else:
                log.emit(event="decoded", result=v["result"], why=rx_events.plain(v["why"]), **base)
        except (OSError, ValueError) as e:
            print(f"{wav.name[:16]}: RX event not written: {e}"[:200], file=sys.stderr)


# A "content wrong" burst's payload is written and kept, and never listed: the core takes every
# listed payload file. Its verdict says so, in the words gale-rx uses (feat/v02-gale-rx-store,
# publish_capture), so the two radios' listings read alike.
WITHHELD_WHY = "content wrong: marked, never sent on; the payload stays beside the recording"
# Reserve leading sync and 110A D_PDU headers after padding for the link.
# Keep the bytes beside the capture even if the node is absent, the segment
# CRC fails or its trailer is missing. A scanner listing cannot reassemble them.
DPDU_SYNC = b"\x90\xeb"
DPDU_WHY = "5066 framing is reserved for the link node. The payload stays beside the recording."


def mark(v):
    """A verdict's why made fit for every reader (rx_events.plain: one line, no frequency), and
    its "content": {"verdict": the result word, "why"}, with the content check's own record
    under "check" when it ran (110A)."""
    v["why"] = rx_events.plain(v.get("why"))
    check = v.pop("_check", None)
    v["content"] = {"verdict": v["result"], "why": v["why"]}
    if check is not None:
        v["content"]["check"] = check


def write_payloads(wav, verdicts):
    """Each decoded burst's payload to CAPTURE.<waveform>.N.bin, named in its verdict. A
    "content wrong" burst's payload, and one of 5066 D_PDUs (DPDU_SYNC), is written too and kept,
    but not named: its verdict gets "withheld" ({payload_bytes, why}) and no payload_file, sha256
    or payload_kind."""
    count = {}
    for v in verdicts:
        wf = "m" + v["waveform"].lower()
        count[wf] = n = count.get(wf, 0) + 1
        pl = v.pop("_payload", None)
        if pl is None:
            continue
        data, kind, bits = pl
        dst = wav.with_suffix(f".{wf}.{n}.bin")
        tmp = dst.with_name("." + dst.name + ".tmp")
        tmp.write_bytes(data)
        os.replace(tmp, dst)
        if v.get("result") == content_check.CONTENT_WRONG:
            v["withheld"] = {"payload_bytes": len(data), "why": WITHHELD_WHY}
            continue
        if data.startswith(DPDU_SYNC) or (v["waveform"].upper() == "110A" and gale_rx.node_payload(data)):
            v["withheld"] = {"payload_bytes": len(data), "why": DPDU_WHY}
            continue
        v.update({"payload_file": dst.name, "payload_bytes": len(data),
                  "sha256": hashlib.sha256(data).hexdigest(), "payload_kind": kind})
        if bits is not None:
            v["payload_bits"] = bits


def pending(d, max_age_h, marked=False):
    """Captures in D, and verdict jobs in D/jobs, with no verdict yet; not one the engine
    has queued itself (.STEM.pending beside it: it runs that one), unless MARKED (no engine
    with a hook runs here: the marks are an earlier run's)."""
    now = time.time()
    for w in sorted(list(Path(d).glob("*.wav")) + list(Path(d, "jobs").glob("*.wav"))):
        if (w.parent / f".{w.stem}.pending").exists() and not marked:
            continue
        if re.search(r"\.m\d+\.melpe\d+$", w.stem):
            continue  # MELPe audio m110a_check wrote beside a capture
        if not w.with_suffix(".json").exists():
            continue  # still open, or not a capture
        if w.with_suffix(".modems.json").exists() or now - w.stat().st_mtime > max_age_h * 3600:
            continue
        yield w


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--offset-hz", type=float)
    ap.add_argument("--m110a", default=M110A)
    ap.add_argument("--m110d", default=M110D)
    ap.add_argument("--appc", default=APPC)
    ap.add_argument("--events", action="store_true", help="write RX event lines (as GALE_RX_EVENTS=1 does)")
    ap.add_argument("--stream-label", default=os.environ.get("GALE_RX_STREAM_LABEL") or "scan",
                    help="plan label for the event log's stream (rsp2:LABEL:WINDOW)")
    ap.add_argument("--pending", metavar="DIR")
    ap.add_argument("--max-age-h", type=float, default=48)
    ap.add_argument("--marked", action="store_true",
                    help="with --pending: also captures an engine marked for its hook (.STEM.pending), "
                         "for when no engine with a hook runs; the mark is cleared after the verdict")
    ap.add_argument("wavs", nargs="*")
    a = ap.parse_args()
    wavs = list(pending(a.pending, a.max_age_h, a.marked)) if a.pending else a.wavs
    bad = 0
    events = None
    if a.events or os.environ.get("GALE_RX_EVENTS") == "1":
        try:
            events = rx_events.RxEvents()
            events.stream_label = a.stream_label
        except (OSError, ValueError) as e:
            print(f"RX event log off: {e}"[:200], file=sys.stderr)
    for w in wavs:
        try:
            v = verdict(w, a.m110a, a.m110d, a.offset_hz, a.appc, events)
        except (OSError, ValueError) as e:
            print(f"{Path(w).name[:16]}: no verdict: {type(e).__name__}: {e}"[:200])
            bad += 1
            continue
        if a.pending and a.marked:
            try:
                os.unlink(Path(w).parent / f".{Path(w).stem}.pending")
            except FileNotFoundError:
                pass
        ok = [x for x in v["verdicts"] if x["success"]]
        print(f"{Path(w).name[:16]}: {len(v['verdicts'])} burst(s), {len(ok)} decoded, offset {v['offset_hz']:+.0f} Hz "
              f"({v['offset_source']}), {v['elapsed_s']} s"
              + "".join(f"\n  {x['waveform']} {x['mode']} {x['bytes']} bytes" for x in ok))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
