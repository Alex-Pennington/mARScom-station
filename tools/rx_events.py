#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""The modem RX event log: one JSON line per event, fsynced, in day files on the data store.

  STORE/greybeard-ale/TERMINAL/modem-rx/rx-YYYYMMDD.jsonl

beside the scanner's words, scan-log and wwv directories (scripts/ale_scan_gangleri.sh). STORE
is $GALE_STORE, default /srv/greybeard-store, as the scanner launcher has it; TERMINAL is
$GALE_TERMINAL, else this host's short name. Schema and API: docs/rx-events.md.

The store is used only while it is a mount point and not mounted read-only (the launcher's own
test: a write to an unmounted store lands on the root filesystem, hidden once it is mounted).
Otherwise, and as soon as opening, writing, flushing or syncing a store file fails (OSError),
it says so once on stderr and writes to the fallback from then on, starting with the line in
hand; the store is not tried again by this writer (tools/daylog.py --fallback). The fallback is
FALLBACK/rx-YYYYMMDD.jsonl, default $GALE_RX_EVENTS_FALLBACK, else local/modem-rx under the
directory above tools/ (or bin/, where a deploy puts this file). Without a fallback, or when it fails too, the write raises.
Every line is flushed and fsynced, the fallback's too. The file is chosen by the UTC day of
the write, and a line cut short by a failed write is ended before the next one
(daylog.DayFile).

Python:
  from rx_events import RxEvents
  log = RxEvents()                         # store, terminal and fallback as above
  log.emit(stream="rsp2:scan:3", src="capture", event="decoded", result="UNVERIFIED", ...)

Shell or C++ (one event per run; exit 0 written, 1 not written, 2 refused by the schema):
  rx_events.py emit stream=rsp2:scan:3 src=live event=heard why="capture opened on traffic"
  rx_events.py emit --json '{"stream": "ft897:net", "src": "recording", "event": "cue"}'
  rx_events.py validate FILE...            # every line against the schema
  rx_events.py path                        # the file this host writes to today
"""
import argparse
import datetime
import json
import os
import re
import socket
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)  # daylog and content_check sit beside this file (python -I adds nothing)
import daylog  # noqa: E402
from content_check import RESULTS  # noqa: E402

STORE_DEFAULT = "/srv/greybeard-store"  # scripts/ale_scan_gangleri.sh's GALE_STORE default
SUBDIR = "modem-rx"
PREFIX = "rx"

SRCS = ("live", "capture", "recording")
EVENTS = ("heard", "decoded", "failed", "checked", "cue", "follow", "lost")
FIELDS = ("t", "stream", "src", "event", "waveform", "mode", "quality_db", "eom", "bytes", "sha256",
          "result", "why", "ref", "decoder", "payload_sha256", "sample_utc")
REQUIRED = ("t", "stream", "src", "event")
T_RE = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$")
# A radio and its plan label, with the channel's index in the plan when there is one.
STREAM_RE = re.compile(r"^[a-z][a-z0-9-]{0,15}:[A-Za-z][A-Za-z0-9_.-]{0,31}(:\d{1,4})?$")
SHA_RE = re.compile(r"^[0-9a-f]{8,16}$")
PAYLOAD_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.@:#+/-]{0,127}$")
MODE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.:+/-]{0,31}$")  # "300L", "WID3 L"
# CUI: no frequency in any field. A number followed by Hz, kHz or MHz (as capture file names
# carry the dial) is refused, whatever field it is in.
FREQ_RE = re.compile(r"\d\s*[kKmM]?Hz", re.I)
FREQ_TEXT_RE = re.compile(r"[-+]?[\d.,]*\d\s*[kKmM]?Hz", re.I)  # the whole number, for plain()
WHY_MAX = 200


class SchemaError(ValueError):
    pass


def utc_ms(t=None):
    """UTC of unix time t (now) as YYYY-MM-DDTHH:MM:SS.mmmZ."""
    t = time.time() if t is None else t
    return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def live_recording_observations(events, side):
    """Read complete live results whose sample times fall inside this recording."""
    try:
        start = datetime.datetime.fromisoformat(side["start_utc"])
        end = datetime.datetime.fromisoformat(side["end_utc"])
    except (KeyError, ValueError, TypeError):
        return []
    radio = side.get("radio")
    if (not radio or start.tzinfo is None or end.tzinfo is None
            or not datetime.timedelta(0) <= end - start <= datetime.timedelta(days=1)):
        return []
    seen = {}
    # The writer rotates by arrival date. A burst near midnight may be logged the next day.
    day = start.date()
    while day <= end.date() + datetime.timedelta(days=1):
        try:
            with open(os.path.join(events, f"rx-{day:%Y%m%d}.jsonl"), encoding="utf-8") as stream:
                for line in stream:
                    try:
                        ev = json.loads(line)
                        if (ev.get("src"), ev.get("event"), ev.get("stream"), ev.get("eom")) != (
                                "live", "decoded", f"{radio}:live", True):
                            continue
                        sample = datetime.datetime.fromisoformat(ev["sample_utc"])
                        digest = ev["payload_sha256"]
                        if not (start <= sample < end and re.fullmatch(r"[a-f0-9]{64}", digest)):
                            continue
                        key = (sample, ev["waveform"], ev.get("mode"), digest)
                        seen[key] = {"sample_utc": ev["sample_utc"], "waveform": ev["waveform"],
                                     "mode": ev.get("mode"), "sha256": digest, "bytes": ev.get("bytes")}
                    except (AttributeError, KeyError, TypeError, ValueError):
                        continue
        except FileNotFoundError:
            pass
        day += datetime.timedelta(days=1)
    return [seen[key] for key in sorted(seen, key=lambda key: key[0])]


def validate(ev):
    """Raise SchemaError unless ev is one event as docs/rx-events.md gives it."""
    if not isinstance(ev, dict):
        raise SchemaError("an event is a JSON object")
    extra = sorted(set(ev) - set(FIELDS))
    if extra:
        raise SchemaError(f"unknown field(s): {', '.join(extra)}")
    for k in REQUIRED:
        if ev.get(k) is None:
            raise SchemaError(f"{k} is required")

    def text(k, pattern=None, choices=None, maxlen=128):
        v = ev.get(k)
        if v is None:
            return
        if not isinstance(v, str) or not v or len(v) > maxlen:
            raise SchemaError(f"{k}: a string of 1-{maxlen} characters")
        if choices is not None and v not in choices:
            raise SchemaError(f"{k}: one of {', '.join(choices)}")
        if pattern is not None and not pattern.match(v):
            raise SchemaError(f"{k}: not in the form docs/rx-events.md gives")
        if FREQ_RE.search(v):
            raise SchemaError(f"{k}: carries a frequency")

    text("t", T_RE)
    text("stream", STREAM_RE)
    text("src", choices=SRCS)
    text("event", choices=EVENTS)
    text("result", choices=RESULTS)
    text("waveform", TOKEN_RE, maxlen=32)
    text("mode", MODE_RE, maxlen=32)
    text("sha256", SHA_RE)
    text("payload_sha256", PAYLOAD_SHA_RE)
    text("sample_utc", T_RE)
    text("ref", TOKEN_RE)
    text("decoder", TOKEN_RE)
    text("why", maxlen=WHY_MAX)
    if isinstance(ev.get("why"), str) and any(c in ev["why"] for c in "\r\n"):
        raise SchemaError("why: one line")
    q = ev.get("quality_db")
    if q is not None and (isinstance(q, bool) or not isinstance(q, (int, float)) or q != q):
        raise SchemaError("quality_db: a number or null")
    e = ev.get("eom")
    if e is not None and not isinstance(e, bool):
        raise SchemaError("eom: true, false or null")
    b = ev.get("bytes")
    if b is not None and (isinstance(b, bool) or not isinstance(b, int) or b < 0):
        raise SchemaError("bytes: a whole number, 0 or more, or null")


def plain(why):
    """why made fit for the log: one line, at most WHY_MAX characters, any frequency removed."""
    if why is None:
        return None
    w = FREQ_TEXT_RE.sub("(frequency removed)", " ".join(str(why).split()))
    return (w[:WHY_MAX - 3] + "...") if len(w) > WHY_MAX else (w or None)


def terminal_name():
    return os.environ.get("GALE_TERMINAL") or socket.gethostname().split(".")[0]


def default_fallback():
    """$GALE_RX_EVENTS_FALLBACK, else local/modem-rx under the directory that holds tools/ (a
    checkout) or bin/ (a deploy)."""
    return os.environ.get("GALE_RX_EVENTS_FALLBACK") or os.path.join(os.path.dirname(HERE), "local", SUBDIR)


def store_usable(root):
    """(True, None), or (False, why) when the store at root must not be written: not a mount
    point, or mounted read-only (scripts/ale_scan_gangleri.sh store_check)."""
    try:
        if not os.path.ismount(root):
            return False, "is not mounted (not a mount point)"
        if os.statvfs(root).f_flag & os.ST_RDONLY:
            return False, "is mounted read-only"
    except OSError as e:
        return False, f"is not readable: {e.strerror or e}"
    return True, None


def say(msg):
    print(f"[rx_events] {msg}", file=sys.stderr, flush=True)


class RxEvents:
    """The event writer. store, terminal and fallback default as the module says; fallback=""
    gives none. Not thread-safe; one writer per process."""

    def __init__(self, store=None, terminal=None, fallback=None, fsync=True):
        self.store = (store if store is not None else os.environ.get("GALE_STORE") or STORE_DEFAULT).rstrip("/") or "/"
        self.terminal = terminal or terminal_name()
        if not re.match(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$", self.terminal):
            raise SchemaError("terminal: a host name")
        self.fallback = default_fallback() if fallback is None else fallback
        self.fsync = fsync
        self.store_dir = os.path.join(self.store, "greybeard-ale", self.terminal, SUBDIR)
        self.out, self.on_store = None, None

    def _open(self):
        if self.out is not None:
            return
        ok, why = store_usable(self.store)
        if ok:
            try:
                os.makedirs(self.store_dir, exist_ok=True)
                self.out, self.on_store = daylog.DayFile(os.path.join(self.store_dir, PREFIX), self.fsync), True
                return
            except OSError as e:
                why = f"is not writable: {e.strerror or e}"
        self._to_fallback(f"store {self.store} {why}")

    def _to_fallback(self, why):
        if not self.fallback:
            raise OSError(f"{why}; nothing to fall back to")
        say(f"{why}; writing to fallback {self.fallback}/{PREFIX}-YYYYMMDD.jsonl from now on")
        os.makedirs(self.fallback, exist_ok=True)
        self.out, self.on_store, self.fallback = daylog.DayFile(os.path.join(self.fallback, PREFIX), self.fsync), False, ""

    def path(self):
        """The file the next line goes to."""
        self._open()
        return self.out.path()

    def emit(self, **ev):
        """Validate one event (t is set to now when not given), append it as one line, flush and
        fsync it. Returns the event written. SchemaError when it does not fit the schema (nothing
        written); OSError when neither the store nor the fallback took it."""
        ev = {k: v for k, v in ev.items() if v is not None}
        ev.setdefault("t", utc_ms())
        validate(ev)
        line = json.dumps({k: ev[k] for k in FIELDS if k in ev}, separators=(",", ":")) + "\n"
        self._open()
        try:
            self.out.write(line)
            return ev
        except OSError as e:
            failed = self.out.path()
            self.out.close()
            self.out = None
            if not self.on_store:
                raise
            self._to_fallback(f"cannot write {failed}: {e.strerror or e}")
        self.out.write(line)
        return ev

    def close(self):
        if self.out is not None:
            self.out.close()
            self.out = None


def parse_kv(items):
    ev = {}
    for it in items:
        k, sep, v = it.partition("=")
        if not sep:
            raise SchemaError(f"{it!r}: want KEY=VALUE")
        if k == "quality_db":
            try:
                v = float(v)
            except ValueError:
                raise SchemaError("quality_db: a number")
        elif k == "bytes":
            try:
                v = int(v)
            except ValueError:
                raise SchemaError("bytes: a whole number")
        elif k == "eom":
            if v not in ("true", "false", "1", "0"):
                raise SchemaError("eom: true or false")
            v = v in ("true", "1")
        ev[k] = v
    return ev


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--store", help="store root (default $GALE_STORE, else /srv/greybeard-store)")
    ap.add_argument("--terminal", help="terminal name (default $GALE_TERMINAL, else this host's)")
    ap.add_argument("--fallback", help="fallback directory (default local/modem-rx); '' for none")
    sub = ap.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("emit", help="write one event")
    e.add_argument("--json", help="the event as one JSON object")
    e.add_argument("fields", nargs="*", help="KEY=VALUE")
    v = sub.add_parser("validate", help="check every line of FILE against the schema")
    v.add_argument("files", nargs="+")
    sub.add_parser("path", help="print the file this host writes to today")
    a = ap.parse_args(argv)
    if a.cmd == "validate":
        bad = 0
        for f in a.files:
            with open(f, encoding="utf-8") as fh:
                for n, ln in enumerate(fh, 1):
                    try:
                        validate(json.loads(ln))
                    except (ValueError, SchemaError) as x:
                        print(f"{os.path.basename(f)}:{n}: {x}")
                        bad += 1
        return 1 if bad else 0
    try:
        log = RxEvents(a.store, a.terminal, a.fallback)
        if a.cmd == "path":
            print(log.path())
            return 0
        ev = json.loads(a.json) if a.json else {}
        if not isinstance(ev, dict):
            raise SchemaError("--json: an object")
        ev.update(parse_kv(a.fields))
        log.emit(**ev)
        log.close()
    except (SchemaError, json.JSONDecodeError) as x:
        say(f"refused: {x}")
        return 2
    except OSError as x:
        say(f"not written: {x}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
