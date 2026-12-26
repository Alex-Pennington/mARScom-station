#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Choice 6's payload mode step: each station's kiosk sends one short plain message to the other in each payload mode
of the run's service's table, each keyed into the dummy load, and the far station's core holds the decode in that mode,
every byte the one sent (docs/test-procedure.md, "Choice 6: payload modes on the air").

  python3 -I tools/payload_modes_leg.py [--bare-from DIR]
  python3 -I tools/payload_modes_leg.py step0       on a station: its Step 0 service and payload modes, one JSON line

T1 keys the payload modes on its self-receive stand only (apps/gale-web/e2e-roundtrip/payload-modes.spec.ts). This is
the two-station walk, e2e-roundtrip/payload-air.spec.ts's T3 test, Gangleri to Har, then Har to Gangleri:
  1. Read only, before anything is asked: the service is the one each station's tables opt in for Step 0
     (keying.step0_bench, tools/services.py step0_service), read on the station from its own checkout. No service
     opted in, more than one, one that does not transmit, the two stations opting in different services, or a table
     or a core's services_list with no payload mode for it: refused, exit 2. The code names no service: the tables
     choose it (docs/services.md).
  2. Both stations idle (tools/standing_leg.py wait_idle), LQA polled before the first walk and after a failed
     walk, both idle parks confirmed on the ranked channel, and the sender's queued and written messages read.
  3. The walk, through both kiosks' relays: for each mode in the table's order, the sender's COMPOSE takes the PLAIN
     template, the far station's address, a short body and the mode, each by keys; the y question must name the mode,
     or no y is given. The body carries the run's tag, and the far core must not hold its decode before the send.
     Within RX_WAIT_MS the far core must hold DEC- and the sha256 of the body's bytes, its decode line giving that
     full sha256 and byte count, and its reception in that waveform and mode, once the controller's report is in (a live
     row reads report "none" until then): the content check is every byte against the bytes sent. The receive path decodes live (ROADMAP §3); its rx_log lines for a far station's burst (decoded,
     then the re-encode check's verdict, docs/rx-events.md) are not this step's check, and neither the modem's
     quality nor a recording decoded later stands for it. After a decode FAIL or LINK QUALITY,
     clean up and poll again for the next mode. A harness fault or refusal stops the set.
     Each key goes into the dummy load its station's DUMMY
     LOAD step confirmed, as every send of choice 6 does.
  4. Whatever happened: both kiosks brought home, and a message of this walk's still waiting to go on the sender (one
     not there before step 2, its body the walk's) cancelled through the sender's kiosk (MSG-OUTBOX, x, y), logged.
Exit 0 pass, 1 fail, 2 refused before the affected walk, 3 driver error. It asks nothing (ROADMAP 4.1 rule 13); every
address is masked.
"""
import argparse
import codecs
import datetime
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, HERE)
import mode_table  # noqa: E402

import link_quality as lq  # noqa: E402

PAIR = ("gangleri", "har")
DEFAULT_MODES = ("600S", "75S", "75L", "1200S")
STEP_TITLE = "the payload mode step"
CHECKOUT = "~/greybeard-ale"   # each station's own checkout, where the station side runs
SPEC_T3 = "T3 payload modes"
RESULT = "payload-air"      # the spec's result file, $GALE_RT_OUT/payload-air.json
MARK = "PAYLOAD STEP "      # payload-air.ts body(): what the walk's own messages start with
LEFT_STATES = ("queued", "written")


class Refused(Exception):
    """Refused before the affected walk (exit 2)."""


class DriverError(Exception):
    """A station that could not be read (exit 3)."""


def step0_side(load=None):
    """On the station: the service its tables opt in for Step 0, and that table's payload modes. One JSON-able dict:
    {ok, service, payload_modes} or {ok: false, why}."""
    import services
    try:
        table = (load or services.step0_service)()
    except services.ServiceError as e:
        return {"ok": False, "why": str(e)}
    radio = table.get("radio") if isinstance(table.get("radio"), dict) else {}
    return {"ok": True, "service": table["service"],
            "payload_modes": [m for m in radio.get("payload_modes") or [] if isinstance(m, str) and m]}


def step0_on(station, run=subprocess.run):
    """A station's step0_side, over ssh from its own checkout."""
    argv = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", station,
            f"cd {CHECKOUT} && python3 -I tools/payload_modes_leg.py step0"]
    try:
        p = run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired:
        raise DriverError(f"{station}: the station side did not answer within 60 s") from None
    try:
        return json.loads((p.stdout or "").strip().splitlines()[-1])
    except (IndexError, ValueError):
        tail = ((p.stderr or "").strip().splitlines() or ["no output"])[-1]
        raise DriverError(f"{station}: the station side gave no report (exit {p.returncode}: {tail[:200]})") from None


def opted_in(reports):
    """The one service both stations' tables opt in for Step 0, and each station's payload modes for it. Refused
    when a station opts in none, or more than one, or the two differ, or a table lists no payload mode."""
    for st in PAIR:
        r = reports.get(st) or {}
        if r.get("ok") is not True:
            raise Refused(f"{st}: {r.get('why') or 'no Step 0 service read'}")
        if not r.get("payload_modes"):
            raise Refused(f"{st}: its Step 0 service's table lists no payload mode")
    got = {reports[st]["service"] for st in PAIR}
    if len(got) != 1:
        raise Refused("the two stations opt in different services for Step 0")
    return got.pop(), {st: list(reports[st]["payload_modes"]) for st in PAIR}


def payload_modes(services_reply, service):
    """The payload modes the service's table lists (services_list payload_modes), in its order."""
    if services_reply.get("ok") is not True:
        raise Refused("services_list did not answer ok")
    row = next((x for x in services_reply.get("services") or [] if isinstance(x, dict) and x.get("service") == service),
               None)
    if row is None:
        raise Refused(f"no service {service} in its services_list")
    return [m for m in row.get("payload_modes") or [] if isinstance(m, str) and m]


def walk_rows_left(io):
    """The ids of the walk's own messages waiting to go on this station (the core's queue), in its order: an outgoing
    row, queued or written, whose body starts with MARK. A row without it is never named."""
    r = io.api({"cmd": "queue", "limit": 1000}) or {}
    if r.get("ok") is not True:
        raise RuntimeError(f"{io.station}: the core's queue did not answer ok")
    return [str(m["id"]) for m in r.get("messages") or []
            if isinstance(m, dict) and m.get("id") and m.get("direction", "out") == "out"
            and str(m.get("state") or "").lower() in LEFT_STATES and str(m.get("body") or "").lstrip().startswith(MARK)]


AIR_WAIT = "its core holds the {mode} decode of the bytes sent"   # payload-air.ts sendInMode: the far decode's wait
ROW_NONE = re.compile(r'last seen \{\s*"row"\s*:\s*"none"\s*\}')
NOT_RUN = "not run: an earlier mode failed"


def air_miss(result, watch):
    """The LINK QUALITY line when the walk's one failed mode is the wait for the far decode and the stations' records
    show the sender keyed and the far decoder missed or corrupted the payload (tools/link_quality.py), else
    None. A failed content check, a refusal, a y question that did not name the mode and every other step fail."""
    steps = [x for x in result.get("steps") or [] if isinstance(x, dict)]
    bad = [x for x in steps if not x.get("ok") and x.get("error") != NOT_RUN]
    if watch is None or len(bad) != 1 or result.get("ok") is True:
        return None
    err, mode = str(bad[0].get("error") or ""), str(bad[0].get("mode") or "")
    if not mode or AIR_WAIT.format(mode=mode) not in err or "not within" not in err or "content check" in err:
        return None
    kind = "110d" if mode.startswith("D") else "payload"
    # The standalone decoder reports WIDs. Earlier sends of other WIDs cannot raise this count.
    sent = 1 + sum(1 for x in steps if x.get("ok") and
                   (kind != "110d" or str(x.get("mode") or "")[:-1] == mode[:-1]))
    dec = re.search(re.escape(AIR_WAIT.format(mode=mode)) + r", DEC-([0-9a-f]{12}):", err)
    return watch.judge(f"{mode}: the far station's core never held the decode", expected=sent, kind=kind,
                       payload=dec.group(1) if dec else None, mode=mode,
                       row_missing=bool(ROW_NONE.search(err)))


def mismatch_evidence(step, number, rec, io):
    """Compare only digest-verified bytes. Bit offsets start at the MSB of byte zero."""
    meta = rec.get("burst_meta", {})
    evidence = dict(mode=step["mode"], decoded_bytes=rec["bytes"], decoded_sha256_prefix=rec["sha256"],
                    burst_meta=meta, snr_db=meta.get("snr_db", "SNR not recorded"))
    for field in ("burst", "delivered", "lag_s", "snr_db", "evm_db", "input_level_dbfs", "wid",
                  "modem_lines_skipped", "rate", "bf"):
        if type(rec.get(field)) in (int, float):
            evidence[field] = rec[field]
    # Mirror payload-air.ts body(), including the walk-local (possibly resumed) ordinal.
    sent = f"{MARK}{step['mode']} {number} T{step.get('tag', '')}".encode()
    if f"DEC-{hashlib.sha256(sent).hexdigest()[:12]}:" not in step["error"]:
        return dict(evidence, unavailable="sent digest mismatch")
    evidence["sent_bytes"] = len(sent)
    try:
        row = io.api({"cmd": "get", "id": "DEC-" + rec["sha256"][:12]})
        # Core escapes backslash, tab, CR and non-printable bytes (\xNN).
        decoded = codecs.escape_decode(row["messages"][0]["body"].encode("ascii"))[0]
        if (row.get("ok") is not True or len(decoded) != rec["bytes"]
                or not hashlib.sha256(decoded).hexdigest().startswith(rec["sha256"])):
            return dict(evidence, unavailable="decoded row does not match reception")
    except Exception:  # A missing row or failed diagnostic read must leave the original FAIL intact.
        return dict(evidence, unavailable="decoded bytes unavailable")

    xor, bits, runs = {}, [], []
    for i, (a, b) in enumerate(zip(sent, decoded)):
        mask = a ^ b
        if mask:
            xor[str(i)] = f"{mask:02x}"
        for j in range(8):
            if mask & (128 >> j):
                bit = 8 * i + j
                if not bits or bit != bits[-1] + 1:
                    runs.append(0)
                runs[-1] += 1
                bits.append(bit)
    # A missing or extra byte has no XOR partner.
    if len(sent) != len(decoded):
        evidence["unpaired_from_byte"] = min(len(sent), len(decoded))
    return dict(evidence, xor=xor, bits_msb0=bits, bit_count=len(bits), run_lengths=runs)


def report(result, code, log, sender, receiver, out, watch=None, io=None, evidence_path=None):
    """The walk's steps as PASS and FAIL lines. 0 or 1. watch: this direction's link_quality.Watch."""
    if result is None:
        out(f"FAIL {sender} to {receiver}: the walk gave no result "
            f"({'it did not end in time' if code is None else f'exit {code}'}; log: {log})")
        return 1
    miss = air_miss(result, watch) if code == 1 else None
    for number, s in enumerate(result.get("steps") or [], 1):
        if s.get("error") == NOT_RUN:
            continue
        diagnostic = ""  # Keep private measurements out of the mode table's cause.
        detail = getattr(watch, "payload_detail", None)
        if detail and not miss and not s.get("ok"):
            rec = getattr(watch, "payload_record", None)
            if rec and io and ROW_NONE.search(s["error"]):
                diff = mismatch_evidence(s, number, rec, io)
                diagnostic = " byte diff " + json.dumps(diff)
                if evidence_path:
                    try:
                        fd = os.open(evidence_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                        with os.fdopen(fd, "w") as f:
                            f.write(json.dumps(diff, indent=2) + "\n")
                    except OSError:
                        diagnostic += " (could not save byte diff)"
            s = dict(s, error=ROW_NONE.sub(detail, s["error"]))
        words = f"{s.get('name')}{': ' + s['note'] if s.get('note') else ''}{': ' + s['error'] if s.get('error') else ''}"
        if s.get("mode"):
            mode_table.record(mode_table.payload(s["mode"]), sender, s.get("ok"), s.get("error") or words,
                              miss if not s.get("ok") else None,
                              silent=getattr(watch, "silent_proof", None) if code == 1 and not s.get("ok") else None)
        if miss and not s.get("ok"):
            out(miss)
            continue
        out(f"{'PASS' if s.get('ok') else 'FAIL'} {words}{diagnostic}")
    if miss:
        return 0
    if result.get("ok") is True and code == 0:
        return 0
    if result.get("ok") is True:
        out(f"FAIL {sender} to {receiver}: every mode passed, and the walk exited {code} (log: {log})")
    return 1


def attempted_modes(result, code, modes):
    """Return the attempted prefix length only for a complete walk or a far decode failure."""
    if not result:
        return None
    steps = result.get("steps") or []
    if [step.get("mode") for step in steps] != list(modes):
        return None
    for n, step in enumerate(steps, 1):
        if step.get("ok") is True:
            continue
        if (code != 1 or result.get("ok") is not False or step.get("ok") is not False
                or any(s.get("ok") is not False or s.get("error") != NOT_RUN for s in steps[n:])):
            return None
        # Only sendInMode's receive timeout and byte/mode check are mode outcomes.
        # In particular, never resume on a failed confirmation or controller read.
        mode = step["mode"]
        error = step.get("error") or ""
        wait = re.escape(AIR_WAIT.format(mode=mode))
        if (re.match(rf"^[^:]+: {wait}, DEC-\w+: not within \d+ ms", error)
                or re.match(rf"^[^:]+: the {re.escape(mode)} decode DEC-\w+ fails the content check:", error)):
            return n
        return None
    return len(steps) if code == 0 and result.get("ok") is True else None


def direction(sender, receiver, ios, spec, modes, out, cancel=None, home=None, watch=None, prepare=None):
    """One direction: idle, the walk, then the kiosks home and this walk's messages left waiting cancelled.
    Return status, attempted count (None stops the set), and whether to poll again.
    spec(sender, receiver): (the walk's result or None, its exit code or None, its log)."""
    import standing_leg
    cancel = cancel or standing_leg.cancel_test_rows
    tx = ios[sender]
    if not standing_leg.wait_idle(ios, (sender, receiver), f"both stations idle before {sender} keys", out):
        if sender == PAIR[1]:
            defer_idle(out)
        return 1, None, True
    prior = set(walk_rows_left(tx))
    cleanup_ok = True
    try:
        if prepare:
            prepare()
        # Count only payload keys, never the poll or its reply.
        w = watch(sender, receiver).begin() if watch else None
        result, code, log = spec(sender, receiver)
        count = attempted_modes(result, code, modes)
        rc = report(result, code, log, sender, receiver, out, w, ios[receiver],
                    Path(log).with_name("payload-diff.json") if log else None)
        for step in (result or {}).get("steps") or []:
            if step.get("mode") and step.get("error") != NOT_RUN:
                verdict = "PASS" if step.get("ok") else "FAIL" if rc else "LINK QUALITY (#190)"
                out(f"Payload {step['mode']} {sender} to {receiver}: {verdict}")
    finally:
        for st in (sender, receiver):
            try:
                (home or (lambda io: None))(ios[st])
            except Exception as e:  # noqa: BLE001 - named; the cancel still runs
                cleanup_ok = False
                out(f"{st}: the kiosk did not go home: {type(e).__name__}")
        try:
            mine = [m for m in walk_rows_left(tx) if m not in prior]
        except Exception as e:  # noqa: BLE001
            out(f"FAIL {sender}: its queue could not be read for this walk's messages: {type(e).__name__}: {e}")
            mine, cleanup_ok = [], False
        if cancel(tx, mine, "this walk's message left waiting to go:", out):
            cleanup_ok = False
    if not cleanup_ok or count is None:
        rc, count = 1, None
    # The reverse walk already waits after the forward one.
    if rc and sender == PAIR[1] and not settle(ios, out):
        defer_idle(out)
        count = None
    return rc, count, not result or not result.get("ok")


def pending_idle():
    return Path(REPO) / "local" / "payload-modes-leg" / "pending-idle"


def defer_idle(out):
    marker = pending_idle()
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()
    except OSError as exc:
        out(f"payload cleanup: could not save pending idle wait: {type(exc).__name__}")


def settle(ios, out):
    """A resumed walk waits for idle before sending. T2 also needs the controller answering after the last FAIL."""
    import agent_walk as aw
    import standing_leg
    try:
        if standing_leg.wait_idle(ios, PAIR, "both stations idle after failed payload walk", out):
            return all(aw.run_check(ios[st], "core", "")[0] == "pass" for st in PAIR)
    except (aw.DriverError, OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        out(f"payload cleanup: could not confirm idle: {type(exc).__name__}")
    return False


def finish_cleanup(out):
    """Before the next payload prekey, finish an interrupted idle wait without touching either kiosk."""
    import station_read
    marker = pending_idle()
    if not marker.exists():
        return
    import agent_walk as aw
    with tempfile.TemporaryDirectory() as logs:
        ios = {st: aw.StationIO(st, logs, ctl=False, **station_read.install_of(aw, st)) for st in PAIR}
        try:
            if settle(ios, lambda line: out(aw.mask(line))):
                marker.unlink(missing_ok=True)
        finally:
            for io in ios.values():
                io.close()


def run(ios, reports, spec, out=print, cancel=None, home=None, watch=None, selected=DEFAULT_MODES, prepare=None):
    """Both directions in the service the stations' tables opt in for Step 0 (reports: step0_side per station); the
    exit code. Refused (exit 2) before the affected walk. spec(sender, receiver, service, selected) runs one direction's walk."""
    service, table_modes = opted_in(reports)
    for st in PAIR:
        modes = payload_modes(ios[st].api({"cmd": "services_list"}), service)
        if not modes:
            raise Refused(f"{st}: its core's services_list lists no payload mode for {service}")
        for mode in selected:
            if mode not in table_modes[st]:
                raise Refused(f"{st}: {service}'s table does not list payload mode {mode or '(empty)'}")
            if mode not in modes:
                raise Refused(f"{st}: its core's services_list does not list payload mode {mode} for {service}")
        out(f"{st}: {service} payload modes: {', '.join(modes)} (its table: {', '.join(table_modes[st])})")
    rc = 0
    repoll = True
    for sender, receiver in (PAIR, PAIR[::-1]):
        remaining = selected
        if os.getenv("GALE_MODE_KEYS"):
            remaining = tuple(m for m in selected if mode_table.selected(mode_table.payload(m), sender))
        if not remaining:
            continue
        out(f"== {sender} keys each payload mode to {receiver}, {receiver} decodes each")

        def walk(s, r):
            return spec(s, r, service, remaining)

        def before_walk():
            if prepare:
                prepare(sender, receiver, service, remaining, repoll)

        while remaining:
            result, count, repoll = direction(sender, receiver, ios, walk, remaining, out,
                                              cancel, home, watch, before_walk)
            if count is None:
                return 1
            rc = result or rc
            remaining = remaining[count:]
    return rc


def step_line(value):
    """The menu's step line for this step's exit (scripts/test-menu.sh leg_step reads the same words)."""
    return {0: "exit 0", 1: "exit 1", 2: "refused (exit 2)", 3: "driver error (exit 3)"}.get(value, f"exit {value}")


def poll_channel(ios, addrs, service):
    """Use the menu's ALE poll, including its opt-in and undo, without a follow-up link."""
    import ale_leg
    import agent_walk as aw
    selection = {}
    caller = os.getenv("GALE_ALE_CALLER") or PAIR[1]
    called = os.getenv("GALE_ALE_CALLED") or PAIR[0]
    if {caller, called} != set(PAIR):
        raise Refused("LQA poll requires both payload stations")

    refusal = None

    def report(line):
        nonlocal refusal
        if line.startswith("refused: GALE_LQA_REUSE_S"):
            refusal = line.removeprefix("refused: ")
        elif line.startswith(("REUSE LQA ", "FAIL GALE_LQA_REUSE_S")):
            print(aw.mask(line))

    rc = ale_leg.lqa_leg(caller, called, ios, addrs, out=report, selection=selection)
    if rc == ale_leg.EXIT_HARNESS:
        raise DriverError("LQA poll could not set or restore controller settings")
    if refusal:
        raise Refused(refusal)
    return selection.get(service) if rc == 0 else None


def park_pair(ios, service, label):
    """Plain SIS uses the current channel. Check both CAT readbacks before the browser starts."""
    for io in ios.values():
        if not io.ctl_call({"cmd": "payload_test_park", "service": service, "channel": label}).get("ok"):
            raise Refused(f"{io.station}: cannot use the LQA poll choice")

    def parked(io):
        status = io.ctl_status()
        return (status.get("send_channel", {}).get(service) == label
                and any(r.get("transmit") and r.get("service") == service and r.get("radioChannel") == label
                        and r.get("source") == "park" and not r.get("claim") for r in status.get("radios", [])))

    deadline = time.monotonic() + 60
    while True:
        if all(parked(io) for io in ios.values()):
            return
        if time.monotonic() >= deadline:
            raise Refused("both stations did not settle on the LQA poll choice")
        time.sleep(1)


def clear_park(ios):
    import agent_walk as aw
    failed = []
    for io in ios.values():
        try:
            if io.ctl_call({"cmd": "payload_test_park", "channel": None}).get("ok"):
                continue
        except (aw.DriverError, OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            pass
        failed.append(io.station)
    if failed:
        raise DriverError(f"could not clear the payload park on {', '.join(failed)}")


def main(argv=None):
    import station_read
    import agent_walk as aw
    import fresh_station
    import standing_leg
    ap = argparse.ArgumentParser(prog="payload_modes_leg", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("where", nargs="?", choices=("step0",), help="on a station: its Step 0 service, one JSON line")
    ap.add_argument("--bare-from", default=fresh_station.DEFAULT_BARE)
    ap.add_argument("--modes", help="comma-separated payload modes in send order")
    ap.add_argument("--matrix-start", type=int)
    a = ap.parse_args(argv)
    selected = tuple(a.modes.split(",")) if a.modes is not None else DEFAULT_MODES
    if a.where == "step0":
        print(json.dumps(step0_side()))
        return 0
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
    utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    base = os.path.join(REPO, "local", "payload-modes-leg", utc)
    os.makedirs(base, exist_ok=True)
    ios, rc = {}, 3
    try:
        for st in PAIR:
            d = os.path.join(base, st)
            os.makedirs(d, exist_ok=True)
            ios[st] = aw.StationIO(st, d, ctl=True, **station_read.install_of(aw, st))
        names = {}
        for st in PAIR:
            ios[st].open()
            names[st] = str(ios[st].api({"cmd": "status"}).get("station") or "")
            if not names[st]:
                raise aw.DriverError(f"{st}: the core's status names no station call")
        reports = {st: step0_on(st) for st in PAIR}

        polls = []

        def result_path(sender, receiver, modes):
            rundir = Path(base) / f"{sender}-to-{receiver}"
            if len(modes) < len(selected):
                rundir = rundir.with_name(f"{rundir.name}-from-{len(selected) - len(modes) + 1}")
            return rundir / "roundtrip" / f"{RESULT}.json"

        def prepare(sender, receiver, service, modes, repoll):
            path = result_path(sender, receiver, modes)
            path.parent.mkdir(parents=True, exist_ok=True)
            if not repoll:
                park_pair(ios, service, polls[-1]["channel"])
                return
            if polls:
                clear_park(ios)
            poll = {"utc": mode_table.utc(), "outcome": "error"}
            polls.append(poll)
            out("== LQA poll before the payload walk")
            try:
                label = poll_channel(ios, addrs, service)
                if not label:
                    raise Refused("LQA poll found no usable channel for the Step 0 service")
                poll["channel"] = label
                park_pair(ios, service, label)
                poll["outcome"] = "selected"
            except Refused:
                poll["outcome"] = "refused"
                raise
            finally:
                # Preserve the poll even if the browser never starts or exits without a result.
                path.write_text(json.dumps({"ok": False, "polls": polls, "steps": []}))

        def spec(sender, receiver, service, modes):
            path = result_path(sender, receiver, modes)
            rundir = str(path.parent.parent)
            for st in (sender, receiver):
                aw.kiosk_home(ios[st], out=lambda s: None)
            e = aw.t3_env(ios, names, service, rundir, addrs, pair=(sender, receiver))
            e["GALE_RT_PAYLOAD_RX_CTL"] = ios[receiver].ctl
            e["GALE_RT_PAYLOAD_TX_CTL"] = ios[sender].ctl
            e["GALE_RT_PAYLOAD_CHANNEL"] = polls[-1]["channel"]
            e["GALE_RT_PAYLOAD_STEP"] = "1"
            e["GALE_RT_PAYLOAD_MODES"] = ",".join(modes)
            code, log = standing_leg.run_spec(e, aw.GALE_WEB, rundir, SPEC_T3, timeout_s=30 * 60)
            res = standing_leg.read_result(path)
            aw.mask_tree(rundir)
            if not res or "polls" in res:  # only the pre-walk record remains
                return None, code, log
            # Annotate only the local, masked copy. A browser diagnostic can
            # also quote a reception label, so strip it before report().
            record = json.loads(path.read_text())
            record["polls"] = polls
            for step in record.get("steps", []):
                if step.get("mode") and step.get("error") != NOT_RUN:
                    step["channel"] = polls[-1]["channel"]
            path.write_text(json.dumps(record, indent=2))
            for step in res.get("steps", []):
                if step.get("error") and step["error"] != NOT_RUN:
                    for poll in polls:
                        step["error"] = step["error"].replace(poll["channel"], "<masked>")
            return res, code, log

        out(f"== payload modes on the air: {PAIR[0]} to {PAIR[1]}, then back, in the Step 0 service, into the dummy loads")
        def watch(sender, receiver):
            return lq.Watch(sender, receiver, matrix_start=a.matrix_start if len(selected) == 1 else None)

        try:
            rc = run(ios, reports, spec, out=out, home=lambda io: aw.kiosk_home(io, out=lambda s: None),
                     watch=watch, selected=selected, prepare=prepare)
        finally:
            if any("channel" in poll for poll in polls):
                clear_park(ios)
    except Refused as e:
        out(f"refused: {e}")
        rc = 2
    except (DriverError, aw.DriverError, OSError, RuntimeError, ValueError, subprocess.SubprocessError) as e:
        out(f"driver error: {type(e).__name__}: {e}")
        rc = 3
    finally:
        for io in ios.values():
            io.close()
    out(f"{STEP_TITLE}: {step_line(rc)}")
    return rc


if __name__ == "__main__":
    import leg_stop
    leg_stop.install()
    import agent_walk
    with mode_table.recording(agent_walk.mask):
        sys.exit(main())
