#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Backfill terminal RX observations or export a private UTC range to a new JSONL file."""
import argparse
from contextlib import closing
import datetime as dt
import json
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import burst_meta as meta
import gale_flac
import gale_rx as rx


def windows(path):
    """50 ms mean-square power, channels averaged, full scale 32768. Read in bounded blocks."""
    import ctypes
    import os
    import numpy as np
    lib, info = gale_flac.lib(), gale_flac.SF_INFO()
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    stream = lib.sf_open_fd(fd, gale_flac.SFM_READ, ctypes.byref(info), 1)
    if not stream:
        os.close(fd)
        raise OSError("invalid recording")
    try:
        step = info.samplerate // 20
        block = np.empty((step * 100, info.channels), dtype="<i2")
        chunks = []
        while True:
            n = lib.sf_readf_short(stream, block.ctypes.data, len(block))
            if n < step:
                break
            x = block[:n // step * step].mean(axis=1).reshape(-1, step) / 32768
            chunks.append(np.mean(x * x, axis=1))
        return np.concatenate(chunks) if chunks else np.empty(0)
    finally:
        lib.sf_close(stream)


def detect(power):
    """Candidate energy spans, including carriers without a modem report."""
    import numpy as np
    if not len(power):
        return []
    active = np.flatnonzero(power > max(1e-12, np.percentile(power, 20) * 4))
    groups = np.split(active, np.flatnonzero(np.diff(active) > 4) + 1)
    return [(int(g[0]), int(g[-1]) + 1) for g in groups if len(g) >= 4]


def archived(path, origin):
    base = str(path.with_suffix(""))
    results, _ = rx.read_results(base)
    if results:
        raw = ((results.get("m110a") or {}).get("messages") or []) + [
            m for m in (results.get("m110d") or {}).get("messages") or []
            if m.get("acquired") in ("1", "yes", "true")
        ] + ((results.get("appc") or {}).get("bursts") or [])
        for b, m in zip(rx.recording_bursts(results), raw):
            yield {**m, **b}
    else:
        listing = path.parents[2] / "captures" / (path.stem + ".modems.json")
        if listing.is_file() and not listing.is_symlink():
            data = json.loads(listing.read_text())
            for verdict in data.get("verdicts", []):
                yield {**{k: data[k] for k in ("label", "service", "dial_hz", "khz") if k in data}, **verdict}
            for m in data.get("live_only", []):
                t = meta.stamp(m.get("sample_utc"))
                if t is not None:
                    yield dict(m, start_s=t - origin, success=True)


def tuning(data, side=None):
    """Use recorded evidence only. Today's channel table can differ from yesterday's."""
    side = side or {}
    label = data.get("designator") or data.get("label") or data.get("channel")
    if not isinstance(label, str) or (label == "park" and not (data.get("designator") or data.get("label"))):
        label = None
    hz = meta.number(data.get("dial_hz") or data.get("hz"))
    if hz is None and meta.number(data.get("khz")) is not None:
        hz = meta.number(float(data["khz"]) * 1000)
    if side and (not data.get("service") or data["service"] == side.get("service")):
        fallback = tuning(side)
        if ((not label or not fallback["channel"] or label == fallback["channel"])
                and (not hz or not fallback["dial_hz"] or hz == fallback["dial_hz"])):
            label = label or fallback["channel"]
            hz = hz or fallback["dial_hz"]
    return dict(channel=label, dial_hz=int(hz) if hz and hz.is_integer() and 0 < hz < 2**63 else None)


def fill_channels(db, recording, origin, duration, side, runs):
    """Enrich existing observations without replacing their IDs, measurements or prior tuning."""
    reports = {}
    for m in runs:
        if m.get("recording") and Path(m["recording"]).name != Path(recording).name:
            continue
        start = meta.number(m.get("start_s"))
        t = origin + start if start is not None else meta.stamp(m.get("utc", m.get("carrier_sample_utc")))
        if t is not None and origin <= t < origin + duration:
            key = meta.utc(t), m.get("direction", "rx")
            reports.setdefault(key, {}).update({k: v for k, v in m.items() if v is not None})
    with db:
        rows = db.execute("""SELECT id,utc,direction,service,recording FROM bursts
                             WHERE utc>=? AND utc<? AND (recording=? OR recording IS NULL)
                             AND (channel IS NULL OR dial_hz IS NULL)""",
                          (meta.utc(origin), meta.utc(origin + duration), recording))
        for key, utc, direction, service, file in rows:
            report = reports.get((utc, direction), {})
            if service and report.get("service", service) != service:
                report = {}
            evidence = side if file and (not service or side.get("service", service) == service) else {}
            db.fill_channel(key, **tuning(report, evidence))


def observations(path, origin, runs):
    # Old payload-air steps have no UTC. Join only a reported DEC digest to
    # a recording verdict, never infer air times from step position or file mtime.
    passed = {m["digest"]: m for m in runs if m.get("digest")}
    for m in archived(path, origin):
        digest = str(m.get("sha256") or m.get("payload_sha256") or m.get("sha_prefix") or "")[:12]
        if digest in passed:
            report = passed[digest]
            m = dict(m, decoded=True, mode=report["mode"])
            for key in ("service", "channel", "label", "designator", "dial_hz", "khz"):
                if key in report:
                    m.setdefault(key, report[key])
        yield m
    for m in runs:
        if m.get("direction", "rx") != "rx":
            continue
        if m.get("recording") and Path(m["recording"]).name != path.name:
            continue
        t = meta.stamp(m.get("utc", m.get("carrier_sample_utc")))
        if t is not None:
            end = meta.stamp(m.get("no_carrier_sample_utc"))
            yield dict(m, start_s=t - origin, end_s=end - origin if end else m.get("end_s"))


def backfill(conf, day, runs=()):
    import numpy as np
    day = dt.date.fromisoformat(day).isoformat()
    runs = list(runs)
    folder = Path(rx.recordings_dir(conf))
    directory = folder / "rec" / day
    if any(p.is_symlink() for p in (folder, directory.parent, directory)) or not directory.is_dir():
        raise ValueError("expected a recording day under the radio folder")
    count = 0
    with closing(meta.database(rx, conf)) as db:
        for path in sorted(directory.iterdir()):
            if path.suffix.lower() not in (".flac", ".wav") or path.is_symlink() or not path.stat().st_size:
                continue
            side = rx.read_side(str(path.with_suffix("")))
            if side.get("closed") is False:
                continue
            origin = meta.stamp(rx.recorded_utc(side, path.stem))
            if origin is None:
                raise ValueError("recording lacks UTC origin")
            power = windows(path)
            recording = str(path.relative_to(folder.parent))
            reports = list(observations(path, origin, runs))
            fill_channels(db, recording, origin, len(power) / 20, side,
                          reports + [m for m in runs if m.get("direction") == "tx"])
            spans = detect(power)
            matched = set()
            rows = {}
            for m in reports:
                t = meta.number(m.get("start_s"))
                if t is None or not 0 <= t < len(power) / 20:
                    continue
                start = int(t * 20)
                span = next(((a, b) for a, b in spans if a - 2 <= start < b), None)
                if span:
                    matched.add(span)
                end = meta.number(m.get("end_s"))
                stop = round(end * 20) if end and end > t else span[1] if span else start + 20
                if start in rows:
                    old_stop, old = rows[start]
                    m = {**old, **{k: v for k, v in m.items() if v is not None}}
                    if end is None:
                        stop = old_stop
                rows[start] = (stop, m)
            for a, b in spans:
                if (a, b) not in matched and not any(i < b and end > a for i, (end, _) in rows.items()):
                    rows[a] = (b, {})
            for start, (stop, m) in sorted(rows.items()):
                before = power[max(0, start - 40):start]
                floor = float(np.median(before)) if len(before) else float(np.percentile(power, 20))
                decoded = m.get("decoded", m.get("success"))
                if decoded not in (0, 1):
                    decoded = None
                if decoded is None and m.get("modem_verdict"):
                    decoded = m["modem_verdict"] == "accepted"
                values = meta.receive(m, bool(decoded) if decoded is not None else None,
                                      float(np.mean(power[start:max(start + 1, stop)])), floor)
                row = meta.record(origin + float(m.get("start_s", start / 20)), "rx", m.get("mode") or m.get("waveform"),
                                  m.get("service") or side.get("service"), recording,
                                  {**values, **tuning(m, side)}, source="backfill")
                # A live v1 row has a random ID. Replaying its log must not
                # manufacture a second copy under the deterministic backfill ID.
                if not db.execute("""SELECT 1 FROM bursts WHERE utc=? AND direction='rx' AND recording=?
                                     AND mode IS ? AND source='live' LIMIT 1""",
                                  (row["utc"], recording, row["mode"])).fetchone():
                    count += meta.append(db, row)
    return count


def read_runs(paths):
    for path in paths:
        text = path.read_text()
        if path.suffix == ".jsonl":
            items = [json.loads(line) for line in text.splitlines() if line.strip()]
        else:
            data = json.loads(text)
            items = data if isinstance(data, list) else data.get("bursts", [data])
            if isinstance(data, dict):
                for step in data.get("steps", []):
                    match = re.search(r"holds DEC-([0-9a-f]{12})\b", step.get("note") or "")
                    if step.get("ok") is True and step.get("mode") and match:
                        yield dict(digest=match[1], mode=step["mode"],
                                   **{k: step[k] for k in ("service", "channel", "label", "dial_hz") if k in step})
        for item in items:
            if item.get("direction", "rx") in ("rx", "tx") and item.get("event", "burst") == "burst":
                yield item


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--store", required=True, type=Path)
    parser.add_argument("--terminal", required=True)
    parser.add_argument("--radio-table")
    sub = parser.add_subparsers(dest="command", required=True)
    fill = sub.add_parser("backfill")
    fill.add_argument("date")
    fill.add_argument("--results", type=Path, action="append", default=[])
    copy = sub.add_parser("export")
    copy.add_argument("start")
    copy.add_argument("end")
    copy.add_argument("output", type=Path)
    args = parser.parse_args()
    if not args.store.is_absolute() or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", args.terminal):
        parser.error("expected an absolute store root and terminal name")
    conf = dict(rx.DEFAULTS, terminal=args.terminal, store=str(args.store))
    if args.radio_table:
        conf["radio-table"] = args.radio_table
    if args.command == "export":
        with closing(meta.database(rx, conf, read=True)) as db:
            meta.export(db, args.start, args.end, args.output)
    else:
        print(backfill(conf, args.date, list(read_runs(args.results))), "bursts inserted")


if __name__ == "__main__":
    main()
