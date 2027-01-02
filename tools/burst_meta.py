# SPDX-License-Identifier: GPL-3.0-or-later
"""Private terminal burst observations. Channel data stays on the terminal. No payload."""
from collections import deque
from contextlib import closing
import datetime as dt
import json
import logging
import math
import os
from pathlib import Path
import queue
import sqlite3
import stat
import statistics
import threading
import time
import uuid
import wave

TX = ("alc", "po", "swr", "drive_dbfs", "keyed_s")
RX = ("level_dbfs", "floor_dbfs", "snr_db", "sinad_db", "decoded")
FIELDS = ("id", "utc", "source", "direction", "mode", "service", "recording", *TX, *RX, "reasons", "channel", "dial_hz")
# The receiver that heard a burst and the S-meter (bars, 0-15) of the controller's own CAT poll taken during
# it: a table of their own beside bursts, one row per received burst, so the bursts row and schema v2 stay.
HEARD = ("receiver", "smeter")
# A sent burst's ALC or SWR of 0 is the radio's own keyed reply (transmit takes only reads whose F7 says
# transmitting): the meter's lowest step, a reply and not a missing value. The row keeps the 0 and its
# reasons carry "<field>_note", a key that is never a field's name, so a field's own key still means missing.
# The FT-897D's BD into a dummy load answered 20 00 keyed (mARScom-station c08c330:docs/yaesu-cat-undocumented.md, greybeard-ale#88).
ZERO_NOTES = {"alc": "the radio answered, and its ALC meter reads its lowest step",
              "swr": "the radio answered, and its SWR meter reads its lowest step"}
SMETER_KEEP = 256  # S-meter reads kept for the bursts still to be built (one a minute by default)
LQA_FIELDS = ("id", "utc", "service", "peer", "channel", "dial_hz", "kind",
              "rx_ber", "rx_sinad", "tx_ber", "tx_sinad")
SCHEMA = """
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS schema_version(version INTEGER PRIMARY KEY CHECK(version=2));
CREATE TABLE IF NOT EXISTS burst_retention(
 singleton INTEGER PRIMARY KEY CHECK(singleton=1),
 limit_bytes INTEGER NOT NULL CHECK(typeof(limit_bytes)='integer' AND limit_bytes>0));
INSERT OR IGNORE INTO burst_retention VALUES(1,2000000000);
CREATE TABLE IF NOT EXISTS bursts(
 id TEXT PRIMARY KEY NOT NULL, utc TEXT NOT NULL, source TEXT NOT NULL, direction TEXT NOT NULL,
 mode TEXT, service TEXT, recording TEXT, alc REAL, po REAL, swr REAL, drive_dbfs REAL,
 keyed_s REAL, level_dbfs REAL, floor_dbfs REAL, snr_db REAL, sinad_db REAL, decoded INTEGER,
 reasons TEXT NOT NULL, channel TEXT, dial_hz INTEGER) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS burst_time ON bursts(utc);

DROP TRIGGER IF EXISTS immutable_delete;
CREATE TRIGGER IF NOT EXISTS guarded_delete BEFORE DELETE ON bursts
 WHEN NOT pruning(OLD.id)
 BEGIN SELECT RAISE(ABORT,'append only'); END;
CREATE TRIGGER IF NOT EXISTS immutable_replace BEFORE INSERT ON bursts
 WHEN EXISTS(SELECT 1 FROM bursts WHERE id=NEW.id)
 BEGIN SELECT RAISE(IGNORE); END;
CREATE TABLE IF NOT EXISTS heard(
 id TEXT PRIMARY KEY NOT NULL, receiver TEXT, smeter REAL, reasons TEXT NOT NULL) WITHOUT ROWID;
CREATE TRIGGER IF NOT EXISTS heard_update BEFORE UPDATE ON heard
 BEGIN SELECT RAISE(ABORT,'append only'); END;
CREATE TRIGGER IF NOT EXISTS heard_delete BEFORE DELETE ON heard WHEN NOT pruning(OLD.id)
 BEGIN SELECT RAISE(ABORT,'append only'); END;
CREATE TRIGGER IF NOT EXISTS heard_replace BEFORE INSERT ON heard
 WHEN EXISTS(SELECT 1 FROM heard WHERE id=NEW.id)
 BEGIN SELECT RAISE(IGNORE); END;
CREATE TABLE IF NOT EXISTS lqa(
 id TEXT PRIMARY KEY NOT NULL, utc TEXT NOT NULL, service TEXT NOT NULL, peer TEXT NOT NULL,
 channel TEXT NOT NULL, dial_hz INTEGER, kind TEXT NOT NULL,
 rx_ber INTEGER, rx_sinad INTEGER, tx_ber INTEGER, tx_sinad INTEGER) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS lqa_time ON lqa(utc);
CREATE TRIGGER IF NOT EXISTS lqa_update BEFORE UPDATE ON lqa
 BEGIN SELECT RAISE(ABORT,'append only'); END;
CREATE TRIGGER IF NOT EXISTS lqa_delete BEFORE DELETE ON lqa WHEN NOT pruning(OLD.id)
 BEGIN SELECT RAISE(ABORT,'append only'); END;
CREATE TRIGGER IF NOT EXISTS lqa_replace BEFORE INSERT ON lqa
 WHEN EXISTS(SELECT 1 FROM lqa WHERE id=NEW.id)
 BEGIN SELECT RAISE(IGNORE); END;
"""


def utc(t):
    return dt.datetime.fromtimestamp(t, dt.timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def stamp(value):
    if isinstance(value, str):
        try:
            d = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
            return d.timestamp() if d.tzinfo else None
        except ValueError:
            return None
    return number(value)


def number(v):
    try:
        if not isinstance(v, bool) and math.isfinite(float(v)):
            return float(v)
    except (ValueError, TypeError, OverflowError):
        pass
    return None


class _BurstDatabase(sqlite3.Connection):
    # A raw connection lacks the trigger function and also fails closed.
    _prune_id = None
    _fill_id = None

    def fill_channel(self, burst_id, channel, dial_hz):
        if not channel and not dial_hz:
            return
        self._fill_id = burst_id
        try:
            self.execute("""UPDATE bursts SET channel=coalesce(channel,:channel), dial_hz=coalesce(dial_hz,:dial)
                            WHERE id=:id AND (channel IS NULL OR channel=:channel)
                            AND (dial_hz IS NULL OR dial_hz=:dial)
                            AND ((channel IS NULL AND :channel IS NOT NULL)
                              OR (dial_hz IS NULL AND :dial IS NOT NULL))""",
                         dict(id=burst_id, channel=channel, dial=dial_hz))
        finally:
            self._fill_id = None

    def pruning(self, burst_id):
        return self._prune_id is not None and burst_id == self._prune_id


def database(rx, conf, read=False):
    probe = rx.probe_store(conf)
    if not probe["ok"] or not rx.store_same(conf, probe["dev"]):
        raise OSError("terminal store unavailable")
    term = Path(rx.recordings_dir(conf)).parent
    path = term / "burst-meta.sqlite"
    if term.is_symlink() or term.parent.is_symlink() or any(
            Path(str(path) + ext).is_symlink() for ext in ("", "-wal", "-shm", "-journal")):
        raise OSError("unsafe database path")
    if not read:
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_dev != probe["dev"] or st.st_mode & 0o077:
                raise OSError("unsafe database file")
        finally:
            os.close(fd)
    db = sqlite3.connect(path.as_uri() + ("?mode=ro" if read else "?mode=rw"), uri=True,
                         factory=_BurstDatabase)
    try:
        if not read:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='schema_version'").fetchone():
                if db.execute("SELECT version FROM schema_version").fetchall() not in ([(1,)], [(2,)]):
                    raise ValueError("unsupported burst schema")
            if db.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
                raise OSError("store does not support WAL")
            db.execute("PRAGMA synchronous=FULL")
            db.create_function("pruning", 1, db.pruning)
            if db.execute("PRAGMA auto_vacuum").fetchone()[0] != 2:
                db.execute("PRAGMA auto_vacuum=INCREMENTAL")
                # Existing v1 files need a one-time pointer-map rebuild.
                if db.execute("PRAGMA auto_vacuum").fetchone()[0] != 2:
                    db.execute("VACUUM")
            db.create_function("filling_channel", 1, lambda key: key == db._fill_id)
            # Serialize the version check and both ALTERs with other writers.
            # v1 constrained its version marker to 1. Only that marker is replaced.
            with db:
                db.executescript(SCHEMA)
                version = db.execute("SELECT version FROM schema_version").fetchall()
                if version == [(1,)]:
                    db.execute("ALTER TABLE bursts ADD COLUMN channel TEXT")
                    db.execute("ALTER TABLE bursts ADD COLUMN dial_hz INTEGER")
                    db.execute("DROP TRIGGER IF EXISTS immutable_update")
                    db.execute("DROP TABLE schema_version")
                    db.execute("CREATE TABLE schema_version(version INTEGER PRIMARY KEY CHECK(version=2))")
                if not version or version == [(1,)]:
                    original = ",".join(FIELDS[:-2])
                    db.execute(f"""CREATE TRIGGER immutable_update BEFORE UPDATE OF {original} ON bursts
                                   BEGIN SELECT RAISE(ABORT,'append only'); END""")
                    db.execute("""CREATE TRIGGER fill_only BEFORE UPDATE OF channel,dial_hz ON bursts
                                  WHEN NOT filling_channel(OLD.id)
                                    OR (OLD.channel IS NOT NULL AND NEW.channel IS NOT OLD.channel)
                                    OR (OLD.dial_hz IS NOT NULL AND NEW.dial_hz IS NOT OLD.dial_hz)
                                  BEGIN SELECT RAISE(ABORT,'append only'); END""")
                    db.execute("INSERT INTO schema_version VALUES(2)")
        version = db.execute("SELECT version FROM schema_version").fetchall()
        if version != [(2,)] and not (read and version == [(1,)]):
            raise ValueError("unsupported burst schema")
        return db
    except Exception:
        db.close()
        raise


def _prune(db):
    limit = db.execute("SELECT limit_bytes FROM burst_retention").fetchone()[0]
    page_size = db.execute("PRAGMA page_size").fetchone()[0]

    def size():
        return db.execute("PRAGMA page_count").fetchone()[0] * page_size

    wal = Path(db.execute("PRAGMA database_list").fetchone()[2] + "-wal")
    if size() + wal.stat().st_size <= limit:
        return
    # A pinned WAL is temporary overhead. Retry on the next append instead
    # of deleting observations to compensate for a concurrent reader.
    if db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
        return
    if size() <= limit:  # TRUNCATE cleared the WAL.
        return
    removed = 0
    with db:
        db.execute("BEGIN IMMEDIATE")
        limit = db.execute("SELECT limit_bytes FROM burst_retention").fetchone()[0]
        while size() > limit:
            if db.execute("PRAGMA freelist_count").fetchone()[0]:
                db.execute("PRAGMA incremental_vacuum").fetchall()
                continue
            row = db.execute("""SELECT id,utc,'bursts' FROM bursts
                                UNION ALL SELECT id,utc,'lqa' FROM lqa
                                ORDER BY utc,id LIMIT 1""").fetchone()
            if row is None:  # The empty schema itself may exceed the limit.
                break
            db._prune_id = row[0]
            try:
                db.execute(f"DELETE FROM {row[2]} WHERE id=?", (row[0],))
                if row[2] == "bursts":
                    db.execute("DELETE FROM heard WHERE id=?", (row[0],))
            finally:
                db._prune_id = None
            if not removed:
                oldest = row[1]
            newest = row[1]
            removed += 1
    if removed:
        logging.getLogger(__name__).warning("burst-meta-prune removed=%d oldest=%s newest=%s",
                                            removed, oldest, newest)
    db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()


def append(db, row):
    if "rx_ber" in row:
        table, fields = "lqa", LQA_FIELDS
    else:
        table, fields = "bursts", FIELDS
        # A v1 observation can still be waiting in the private transport queue.
        row = {"channel": None, "dial_hz": None, **row}
    with db:
        result = db.execute(f"INSERT INTO {table} ({','.join(fields)}) VALUES ({','.join('?' for _ in fields)})",
                            [json.dumps(row[k], sort_keys=True) if k == "reasons" else row[k] for k in fields])
        heard = row.get("heard") if table == "bursts" else None
        if isinstance(heard, dict):  # a live received burst's receiver and S-meter: their own table
            db.execute("INSERT INTO heard (id,receiver,smeter,reasons) VALUES (?,?,?,?)",
                       (row["id"], heard.get("receiver"), heard.get("smeter"),
                        json.dumps(heard.get("reasons", {}), sort_keys=True)))
    _prune(db)
    return result.rowcount


def export(db, start, end, dest):
    lo, hi = stamp(start), stamp(end)
    if lo is None or hi is None or lo >= hi:
        raise ValueError("expected an increasing UTC interval")
    heard = db.execute("SELECT 1 FROM sqlite_master WHERE name='heard'").fetchone() is not None
    rows = db.execute(("SELECT bursts.*, heard.receiver, heard.smeter, heard.reasons FROM bursts "
                       "LEFT JOIN heard USING(id)" if heard else "SELECT * FROM bursts")
                      + " WHERE utc>=? AND utc<? ORDER BY utc,id", (utc(lo), utc(hi)))
    with os.fdopen(os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
        for values in rows:
            row = dict(zip(FIELDS, values))
            row["reasons"] = json.loads(row["reasons"])
            if heard and values[len(FIELDS) + 2] is not None:
                row.update(zip(HEARD, values[len(FIELDS):]), heard_reasons=json.loads(values[len(FIELDS) + 2]))
            print(json.dumps(row, allow_nan=False), file=f)


def record(t, direction, mode, service, recording, values, source="live", reason=None):
    row = dict.fromkeys(FIELDS)
    row.update(id=uuid.uuid4().hex, utc=utc(t), source=source, direction=direction,
               mode=mode, service=service, recording=recording)
    row.update(values)
    for key in ("mode", "service"):
        if not isinstance(row[key], str):
            row[key] = None
    missing = {}
    for k in ("mode", "service", "recording", *(TX if direction == "tx" else RX)):
        if row[k] is None:
            missing[k] = (reason or "no keyed meter sample") if k in TX[:3] else "unavailable"
    if direction == "tx":
        for k, note in ZERO_NOTES.items():
            if row[k] == 0:  # a keyed reply at the meter's lowest step: kept, and said so (never a bare 0)
                missing[k + "_note"] = note
    if source == "backfill":
        missing.update(dict.fromkeys(TX, "not recorded at the time"))
        row["id"] = uuid.uuid5(uuid.NAMESPACE_URL, f"{recording}/{row['utc']}/{mode}").hex
    row["reasons"] = missing
    return row


def heard_fields(heard):
    """The heard table's fields of one live received burst: heard is ({receiver, smeter}, {field: why
    missing}) from Collector.heard_radio. A missing value is null with its reason, never 0."""
    values, why = heard
    return dict(**{k: values.get(k) for k in HEARD},
                reasons={k: why.get(k, "unavailable") for k in HEARD if values.get(k) is None})


def dbfs(power):
    return round(10 * math.log10(power), 3) if power and power > 0 else None


def receive(m, decoded, power=None, noise=None):
    level = number(m.get("input_level_dbfs"))
    floor = number(m.get("floor_dbfs"))
    snr = number(m.get("snr_db"))
    if snr is None:
        snr = number(m.get("eq_snr_db"))
    blocks = m.get("block_snr_db")
    if snr is None and isinstance(blocks, list) and blocks and all(number(n) is not None for n in blocks):
        snr = statistics.mean(map(float, blocks))
    level = dbfs(power) if level is None else level
    floor = dbfs(noise) if floor is None else floor
    if snr is None and level is not None and floor is not None and 0 < level - floor < 300:
        snr = dbfs(10 ** ((level - floor) / 10) - 1)
    return dict(level_dbfs=level, floor_dbfs=floor, snr_db=snr, sinad_db=number(m.get("sinad_db")), decoded=decoded)


def transmit(samples, peak, seconds):
    values = dict(drive_dbfs=number(peak), keyed_s=number(seconds))
    for key in ("alc", "po", "swr"):
        data = [s[key] for s in samples if s.get("ptt_tx") is True and s.get("ok", True) is True
                and type(s.get(key)) is int and 0 <= s[key] <= 15]
        if key == "po" and not data:
            data = [s["pwr"] for s in samples if s.get("ptt_tx") is True and s.get("ok", True) is True
                    and type(s.get("pwr")) is int and 0 <= s["pwr"] <= 15]
        values[key] = statistics.median(data) if data else None
    return values


def wav_peak(path):
    import numpy as np
    with wave.open(str(path), "rb") as f:
        if f.getsampwidth() != 2:
            return None
        data = np.frombuffer(f.readframes(f.getnframes()), "<i2")
        return dbfs((float(np.max(np.abs(data.astype(float)))) / 32768) ** 2) if data.size else None


def powers(pcm, channels):
    import numpy as np
    x = np.frombuffer(pcm, "<i2").reshape(-1, channels).mean(axis=1) / 32768
    return float(np.mean(x * x)) if len(x) else None


class Collector:
    """The controller only enqueues observations. Disk and audio work run off-loop."""
    def __init__(self, rx, runner):
        self.rx, self.r = rx, runner
        self.audio = deque()
        self.active = {}
        self.jobs = queue.SimpleQueue()
        self.meters = queue.SimpleQueue()
        self.smeters = deque(maxlen=SMETER_KEEP)
        threading.Thread(target=self.observe, daemon=True).start()
        self.pending = Path(runner.pdir) / "burst-pending"
        self.wake = threading.Event()
        self.worker = threading.Thread(target=self.process, daemon=True)
        self.worker.start()
        threading.Thread(target=self.flush, daemon=True).start()

    def pcm(self, data, end):
        # Keep references to immutable recorder blocks, including across file rotations.
        seg = self.r.seg
        self.audio.append((end, data, seg.path if seg else None))
        while self.audio and self.audio[0][0] < end - 180:
            self.audio.popleft()

    def capture(self, t):
        file = None
        for end, _, path in reversed(self.audio):
            if end < t:
                break
            file = path
        if not self.audio or t > self.audio[-1][0] or t < self.audio[0][0] - 1:
            seg = self.r.seg
            return seg.path if seg else None
        return file

    def channel_fields(self, service, channel):
        row = self.r.channel_of(service, channel)[0] if channel else None
        return dict(channel=channel, dial_hz=row.get("dial_hz") if row else None)

    def lqa(self, service, peer, channel, pair, kind):
        rx, tx = pair
        row = dict(id=uuid.uuid4().hex, utc=utc(time.time()), service=service, peer=peer, kind=kind,
                   rx_ber=rx[0], rx_sinad=rx[1], tx_ber=tx[0], tx_sinad=tx[1],
                   **self.channel_fields(service, channel))
        self.jobs.put(("lqa", row))

    def start(self, key, mode, service, wav, observe=False, claim=None, channel=None):
        now = time.time()
        job = dict(t=now, mode=mode, service=service, tuning=self.channel_fields(service, channel),
                   file=self.capture(now), samples=[], peak=None, done=threading.Event(), reason=None)
        self.active[key] = job
        if self.r.unit():
            self.jobs.put(("peak", (job, wav)))
        if observe:
            # A local ALE key needs two CAT reports (gale-key plan and final check).
            # Do not start a passive read in front of either one.
            if not self.r.unit():
                job.update(claim=claim, reports=0)
            elif self.r.conf.get("draws-dry-run") != "yes":
                self.meters.put((job, self.r.cat))

    def radio_report(self, claim):
        if claim is None:
            return
        for job in self.active.values():
            if job.get("claim") == claim:
                job["reports"] += 1
                if job["reports"] == 2:
                    self.meters.put((job, self.r.cat))

    def observe(self):
        while True:
            item = self.meters.get()
            if item is None:
                return
            job, drv = item
            try:
                if not getattr(drv, "offers_tx_meter", False):
                    if not hasattr(drv, "check_tx_meter") or drv.check_tx_meter():
                        job["reason"] = "no TX meter"
                        continue
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline and not job["done"].wait(0.15):
                    if self.r.cat is not drv or self.r.cat_stopped:
                        break
                    lock = getattr(drv, "cat_lock", None)
                    if lock and not lock.acquire(blocking=False):
                        continue
                    try:
                        if job["done"].is_set():
                            break
                        row = drv.read_tx_meter()
                    finally:
                        if lock:
                            lock.release()
                    if not job["done"].is_set() and row.get("ptt_tx"):
                        job["samples"].append(row)
                        break
            except Exception:
                job["reason"] = "TX meter read failed"

    def finish(self, key, rep, times=None):
        job = self.active.pop(key, None)
        if job is None:
            return
        job["done"].set()
        if rep and rep.get("keyed") is True:
            start = stamp((times or {}).get("ptt_on")) or stamp(rep.get("ptt_on"))
            if start and self.audio and self.audio[0][0] <= start <= self.audio[-1][0]:
                job["file"] = self.capture(start)
            self.jobs.put(("tx", (job, rep, times or {})))

    def smeter(self, radio, bars, t=None):
        """One S-meter read that the controller's own poll (rx-status-every-s) has already made: kept so a
        burst heard while it was taken carries it. This makes no CAT read and changes no poll."""
        self.smeters.append((time.time() if t is None else t, radio, bars))

    def heard_radio(self, receiver, t, end):
        """The receiver and the S-meter read during [t, end] (the median of the reads then), and the reason
        for each one that is missing."""
        if not isinstance(receiver, str) or not receiver:
            return dict.fromkeys(HEARD), {"receiver": "the receiving program did not name its receiver",
                                          "smeter": "the receiver is not named"}
        cat = getattr(self.r, "cat_radio", lambda: None)()
        if receiver != cat:
            return dict(receiver=receiver, smeter=None), {"smeter": "this receiver has no CAT S-meter"}
        if self.r.cat is None:  # closed (cat_drop) or reopening: the radio may well give an S-meter
            return dict(receiver=receiver, smeter=None), {"smeter": "CAT was not open at the burst"}
        if not getattr(self.r.cat, "offers_rx_status", False):
            return dict(receiver=receiver, smeter=None), {"smeter": "the radio gives no S-meter by CAT"}
        reads = [bars for at, radio, bars in self.smeters if radio == receiver and t <= at <= end]
        if not reads:
            return dict(receiver=receiver, smeter=None), {"smeter": "no S-meter read during the burst"}
        return dict(receiver=receiver, smeter=float(statistics.median(reads))), {}

    def heard(self, m, decoded, service, channel=None, dial_hz=None, receiver=None):
        end = stamp(m.get("no_carrier_sample_utc")) or time.time()
        t = stamp(m.get("carrier_sample_utc")) or end - 1
        if not 0 < t <= end < 253402300799:
            t, end = time.time() - 1, time.time()
        radio = self.heard_radio(receiver, t, end)
        blocks = [(at, data) for at, data, _ in self.audio if t - 2 <= at <= end]
        # Do not retain the payload or pass it to the writer.
        fields = ("mode", "waveform", "input_level_dbfs", "floor_dbfs", "snr_db", "sinad_db", "block_snr_db")
        measures = {name: m.get(name) for name in fields}
        tuning = self.channel_fields(service, channel)
        if dial_hz is not None:
            tuning["dial_hz"] = dial_hz
        self.jobs.put(("rx", (t, measures, decoded, service, self.capture(t), blocks, tuning, radio)))

    def build(self, kind, args):
        if kind == "tx":
            job, rep, times = args
            start = stamp(times.get("ptt_on")) or stamp(rep.get("ptt_on"))
            off = stamp(times.get("ptt_off"))
            seconds = off - start if off and start and off >= start else rep.get("keyed_s")
            values = transmit(job["samples"], rep.get("peak_dbfs", job["peak"]), seconds)
            t, mode, service, file = start or job["t"], job["mode"], job["service"], job["file"]
            reason, tuning = job["reason"], job["tuning"]
        else:
            t, m, decoded, service, file, blocks, tuning, _ = args
            mode, reason = m.get("mode") or m.get("waveform"), None
            signal, quiet = [], []
            for at, data in blocks:
                try:
                    p = powers(data, self.r.channels)
                except (ImportError, ValueError):
                    break
                if p is not None:
                    (signal if at >= t else quiet).append(p)
            values = receive(m, decoded, statistics.mean(signal) if signal else None,
                             statistics.median(quiet) if quiet else None)
        recording = None
        if file:
            try:
                folder = self.rx.recordings_folder(self.r.conf)
                recording = str(Path(folder) / "rec" / Path(file).parent.name / Path(file).name)
            except (self.rx.Refused, OSError):
                pass
        return record(t, kind, mode, service, recording, {**values, **tuning}, reason=reason)

    def process(self):
        while True:
            item = self.jobs.get()
            if item is None:
                return
            kind, args = item
            try:
                if kind == "peak":
                    args[0]["peak"] = wav_peak(args[1])
                    continue
                row = args if kind == "lqa" else self.build(kind, args)
                self.pending.mkdir(mode=0o700, exist_ok=True)
                # The bursts row is build()'s; the receiver and S-meter ride in the same private file.
                queued = dict(row, heard=heard_fields(args[7])) if kind == "rx" else row
                self.rx.write_json(str(self.pending / (row["id"] + ".json")), queued)
                self.rx.fsync_dir(self.pending)
                self.wake.set()
                # Mirror just the receive measurements into the leg's existing
                # controller log. The carrier sample identifies the same burst.
                if kind == "rx" and args[1].get("waveform") == "110D" and row["decoded"]:
                    self.r.log("appd-meta", mode=row["mode"], carrier_sample_utc=args[0],
                               **{k: row[k] for k in RX})
            except Exception as e:
                self.r.log("burst-meta-unavailable", error=type(e).__name__)

    def flush_once(self):
        files = list(self.pending.glob("*.json"))
        if files:
            with closing(database(self.rx, self.r.conf)) as db:
                for path in files:
                    append(db, json.loads(path.read_text()))
                    path.unlink()  # local transport copy only, after durable commit

    def flush(self):
        while True:
            try:
                self.flush_once()
            except Exception as e:
                self.r.log("burst-meta-pending", error=type(e).__name__)
            self.wake.wait(30)
            self.wake.clear()
