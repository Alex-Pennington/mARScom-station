#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Choice 6: AQC-ALE follow-on, both ways through the kiosks into dummy loads (#184, #186)."""
import argparse
from contextlib import contextmanager
import datetime
import json
import os
from pathlib import Path
import re
import shlex
import signal
import subprocess
import sys
import time

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.append(str(HERE.parent / "tests"))  # rt_stand.Line: keep each y on its prepare connection

import agent_walk as aw
import ale_leg
import arq_ctl
import channels
import deploy_station
import emcon_start
import link_quality as lq
import mode_table
import radio_mode
import scan_services_leg as scan
import services
import test_service
from standing_leg import PAIR, Refused


INTERRUPTS = (signal.SIGINT, signal.SIGHUP, signal.SIGTERM)
REMOTE_TIMEOUT_S = 60  # One station configuration command, including SSH setup.
ARQ_FINISH_S = 15  # Allow a trailing ACK (about 3 s) plus controller and status latency.


@contextmanager
def finish_change():
    """Let an in-flight table replacement finish before undo, and finish both undos before exiting."""
    old = signal.pthread_sigmask(signal.SIG_BLOCK, INTERRUPTS)
    try:
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, old)


def remote(io, argv, data=None):
    if not io.local:
        argv = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", io.station, shlex.join(argv)]
    p = subprocess.run(argv, input=data, capture_output=True, timeout=REMOTE_TIMEOUT_S)
    if p.returncode:
        raise RuntimeError(f"{io.station}: station configuration command exited {p.returncode}")
    return p.stdout


def read_table(io, path):
    return remote(io, ["cat", path])


# Restart a unit in the scope where it exists: appliance-core is a user unit on a station set up by
# scripts/install.sh and a system unit on a deployed one. $1 is the unit.
RESTART_SH = ('export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"; '
              'if systemctl cat "$1" >/dev/null 2>&1; then sudo -n systemctl reset-failed "$1" && '
              'sudo -n systemctl restart "$1"; else systemctl --user reset-failed "$1" && '
              'systemctl --user restart "$1"; fi')


def install(io, path, data):
    # The deploy map's atomic root-owned copy. No bare file or plan is written.
    remote(io, ["sudo", "-n", "python3", "-I", "-c", deploy_station.INSTALL_PY, path, "root", "root", "644", "-"], data)
    # Unlike AQC alone, the temporary automatic mode is also read at startup by the core and Gangleri's keyer.
    units = list(test_service.RESTART_UNITS)
    if io.station == "gangleri":
        units.insert(1, "gale-key.service")
    for unit in units:
        remote(io, ["sh", "-c", RESTART_SH, "restart", unit])
    if read_table(io, path) != data:
        raise RuntimeError(f"{io.station}: {path} readback differs")


def fixture(service):
    if not services.NAME_RE.fullmatch(service):
        raise Refused("invalid service name")
    plans = HERE.parent / "plans"
    original = (plans / "services" / f"{service}.json").read_bytes()
    table = json.loads(original)
    waves = table["radio"]["waveforms"]
    if services.AQC_ALE_WAVEFORM in waves:
        raise Refused(f"{service}: deployed table already enables AQC")
    waves.append(services.AQC_ALE_WAVEFORM)
    modes = table["messages"]["automatic_modes"]
    if services.ALE_FOLLOW_ON_MODE not in modes:
        modes.append(services.ALE_FOLLOW_ON_MODE)
    calling = table["receive"]["park_channel"]
    rows = channels._check(json.loads((plans / "channels" / f"{service}.json").read_bytes()), service)
    picks = channels.follow_on(rows, table, calling, "data", automatic=False)
    if not picks or picks[0] not in channels.follow_on(rows, table, calling, "data", automatic=True):
        raise Refused(f"{service}: no eligible follow-on data row from {calling}")
    return original, json.dumps(table).encode(), calling, picks[0]["label"]


class LiveCase(aw._AqcCase):
    def __init__(self, service, out):
        super().__init__({"phases": [], "first_failure": None}, "ALE follow-on", out)
        self.service = service
        self.link_addresses = {}

    def status(self, x):
        return x.ctl_status()

    def addr(self, x):
        return x.addr

    def links(self, x, peer):
        # linked_view publishes the first mapped station label, which can
        # differ from the short address used for the AQC exchange.
        aliases = self.link_addresses.get(peer, (peer,))
        return [e for e in self.status(x).get("linked") or [] if e.get("to") in aliases]

    def dial_on(self, x, label):
        # claim_tune checks CAT twice before publishing the channel, including on the radio head.
        r = self.radio(x)
        return r.get("service") == self.service and r.get("radioChannel") == label and r.get("radioMode") == radio_mode.DIG

    def at_rest(self, x, rest):
        if not super().at_rest(x, rest):
            return False
        view = scan.scan_view(x.ctl_call({"cmd": "scan_status"}))
        return view is None or (view["reachable"] and view["state"] == scan.SCAN_STATE and self.service in view["services"])

    def ready(self, x, calling, on):
        why = scan.wait_ready(scan.StationScan(x), 60, time.sleep, time.monotonic)
        if why:
            raise RuntimeError(f"{x.k}: {why}")

        def loaded():
            try:
                st = self.status(x)
                ale = st["ale"]
                choices = [e for e in ale["follow_on"] if e["service"] == self.service and e["role"] == "data"]
                return (ale["running"] and (calling in [e["channel"] for e in choices]) == on
                        and self.service in st["sis"]["sockets"] and self.at_rest(x, calling)
                        and x.api({"cmd": "status"})["keying"]["controller"] == "answering")
            except aw.DriverError:
                return False
        if not self.wait_for(loaded, 60):
            raise RuntimeError(f"{x.k}: AQC {'on' if on else 'off'} and calling channel not verified")

    def restore_grants(self, x, before):
        for mode in self.grants(x) - before:
            x.api({"cmd": "standing_off", "mode": mode})
        for mode in before - self.grants(x):
            (self.grant_ale if mode == "ale" else self.grant_follow_on)(x)
        if not self.wait_for(lambda: self.grants(x) == before, 15):
            raise RuntimeError(f"{x.k}: grants differ after restore")


def unfinished(entry):
    return entry.get("result") == "taken" or entry.get("state") in ("building", "receive busy", "ordered", "held")


def burst_detail(entry, kind):
    frames = ",".join(f["type"] for f in entry.get("frames") or [])
    return f"{frames or kind} result={entry.get('result')} state={entry.get('state')}"


def bursts(before, after, service, traffic, details=None):
    """Plain keys are newest first in last. ARQ keys are oldest first in arq.tx."""
    if details is None:
        details = []
    tx = (after.get("arq") or {}).get("tx", [])

    def incomplete(history):
        details.append(f"{history} history incomplete")
        details.extend(burst_detail(e, "ARQ") for e in tx if unfinished(e))
        return 0, 0, 1

    old, new = before["last"], after["last"]
    n = len(new) - len(old)
    if n < 0 or new[n:] != old or len(new) >= 20:
        return incomplete("last")
    # ARQ submissions and SIS answers in last are not radio transmissions.
    plain = [e for e in new[:n] if not e.get("arq")]
    arq = [e for e in new[:n] if e.get("arq")]
    keyed = [e for e in plain if e.get("send") and e.get("result") == "keyed"]
    prior = (before.get("arq") or {}).get("tx", [])
    if tx[:len(prior)] != prior or len(tx) >= arq_ctl.KEEP_TX:
        return incomplete("ARQ")
    details.extend(burst_detail(e, "ARQ") for e in prior if unfinished(e))
    lost = [burst_detail(e, "plain") for e in plain if e not in keyed]
    lost.extend(burst_detail(e, "SIS") for e in arq if e.get("result") not in ("unknown", "delivered"))
    claims = {e["claim"] for e in before["linked"] if e.get("claim") and e.get("service") == service
              and e.get("channel") == traffic}
    keys = tx[len(prior):]
    radio = [e for e in keys if e.get("result") == "sent" and e.get("key_at") and e.get("claim") in claims]
    lost.extend(burst_detail(e, "ARQ") for e in keys if e not in radio)
    if arq and not keys:
        lost.append("ARQ tx missing")
    details.extend(lost)
    keyed.extend(radio)
    on = sum(e.get("service") == service and e.get("channel") == traffic for e in keyed)
    return on, len(keyed) - on, len(lost)


def air_miss(result, pair):
    bad = [s for s in result.get("steps", []) if not s.get("ok")]
    if len(bad) != 1 or bad[0]["name"] not in aw.T3_AIR_STEPS:
        return None
    kind, send, sent, wait = aw.T3_AIR_STEPS[bad[0]["name"]]
    if not re.search(rf": {wait}: not within \d+ ms(?:;|$)", bad[0].get("error") or ""):
        return None
    steps = {s["name"]: s for s in result["steps"] if s.get("ok")}
    sender, receiver = pair if kind == "message" else pair[::-1]
    return lq.judge_send(sender, receiver, f"follow-on {kind} did not arrive",
                         steps.get(send, {}), steps.get(sent, {}), bad[0].get("end_ms"))[0]


class LinkSend(ale_leg.LinkSend):
    def env(self):
        return dict(super().env(), GALE_RT_SERVICE=self.service, GALE_RT_FOLLOW_ON=self.sender)


def failed_step(step):
    """Expose the compose stage without copying kiosk text into proof evidence."""
    name = step["name"]
    if name == "A sends to B":
        error = step.get("error") or ""
        for phrase, stage in (("To field has the focus", "focus"),
                              ("COMPOSE has its form", "form readiness"),
                              ("queued the message and no question", "queued without confirmation question"),
                              ("or the help line saying", "confirmation question"),
                              ("help line names the queued message", "queued message id"),
                              ("the y question", "confirmation details")):
            if phrase in error:
                return f"{name} ({stage})"
    return name


def direction(ios, service, calling, traffic, pair, base, out):
    x, y = (ios[k] for k in pair)
    case = LiveCase(service, out)
    case.link_addresses = {z.addr: getattr(z, "link_addresses", (z.addr,)) for z in (x, y)}
    run = base / f"{x.k}-to-{y.k}"
    run.mkdir()
    sender = LinkSend(ios, x.k, y.k, {k: ios[k].addr for k in pair}, str(run))
    sender.service = service

    def snapshot(k):
        return ios[k].ctl_call({"cmd": "status", "arq": "history"})

    def send(t0):
        before = {k: snapshot(k) for k in pair}
        sender.go()
        result, code, _ = sender.result()
        # The kiosk can finish before the receiver's last ACK reaches radio_done.
        after = {}

        def finished():
            after.update({k: snapshot(k) for k in pair})
            return not any(unfinished(e) for status in after.values()
                           for e in (status.get("arq") or {}).get("tx", []))

        if not case.wait_for(finished, ARQ_FINISH_S):
            after = {k: snapshot(k) for k in pair}
        air = {}
        evidence = []
        for k in pair:
            details = []
            air[k] = bursts(before[k], after[k], service, traffic, details)
            evidence.extend(f"{k.upper()}: {detail}" for detail in details)
        ok = code == 0 and (result or {}).get("ok") is True
        miss = air_miss(result, pair) if result and not ok and code == 1 else None
        failed = [failed_step(s) for s in (result or {}).get("steps", []) if not s.get("ok")]
        return ok, air, [f"kiosk round trip: exit {code}", *failed, *evidence], miss

    def prepare():
        if ale_leg.traffic_ready(sender, x.k, out):
            return send
        case.record("kiosk sender ready", False, time.time(), ["could not start"])
        return None

    try:
        head = "the radio head" if y.k == "har" else "gale-key"
        aw.follow_on_direction(case, x, y, calling, traffic, head, prepare, lq.Watch)
        for step in case.steps:
            out(f"{step['result'].upper()} {step['label']}: {'; '.join(step['evidence'])}")
        return int(case.phase["result"] != "pass")
    finally:
        sender.close()


def walk(ios, service, base, out):
    original, temporary, calling, traffic = fixture(service)
    path = f"{test_service.SERVICES_DIR}/{service}.json"
    case = LiveCase(service, out)
    saved, grants, changed = {}, {}, []
    for k, io in ios.items():
        saved[k] = read_table(io, path)
        if saved[k] != original:
            raise Refused(f"{k}: {path} differs from the deployed table")
        entries = io.ctl_status()["grants"]
        grants[k] = {g["mode"] for g in entries}
        if any(g["service"] != service or g["mode"] not in ("ale", services.ALE_FOLLOW_ON_MODE)
               for g in entries):
            raise Refused(f"{k}: unrelated standing grants would be lost on restart")
    rc = 0
    try:
        for k, io in ios.items():
            changed.append(k)  # a lost reply can follow a successful install
            with finish_change():
                install(io, path, temporary)
            case.ready(io, calling, True)
            if emcon_start.station_released(io, out):   # install restarts the core
                raise RuntimeError(f"{k}: EMCON after the restart is not proved and released")
            out(f"PASS {k}: AQC on for {service}, on {calling}")
        for pair in (PAIR, PAIR[::-1]):
            if not mode_table.selected("ale_follow_on", pair[0]):
                continue
            rc = direction(ios, service, calling, traffic, pair, base, out) or rc
    finally:
        with finish_change():
            for k in reversed(changed):
                io = ios[k]
                try:
                    install(io, path, saved[k])
                    case.ready(io, calling, False)
                    if emcon_start.station_released(io, out):
                        raise RuntimeError("EMCON after the restart is not proved and released")
                except Exception as e:
                    out(f"FAIL {k}: check {path}, restore failed: {type(e).__name__}: {e}")
                    rc = 1
                else:
                    out(f"PASS {k}: {path} restored byte for byte, AQC off")
                try:
                    case.restore_grants(io, grants[k])
                    out(f"PASS {k}: grants restored")
                except Exception as e:
                    out(f"FAIL {k}: check grants, restore failed: {type(e).__name__}: {e}")
                    rc = 1
    return rc


# MIL-STD-188-141B Appendix A §A.5.8.1.3.1, character set §A.5.8.1.3.2.
AQC_LIMIT = 6
AQC_RULE = "MIL-STD-188-141B §A.5.8.1.3.1"


def choose_service(ios, out):
    candidates = []
    identities = {}
    for k, io in ios.items():
        reply = io.api({"cmd": "services_list"})
        if reply.get("ok") is not True:
            raise Refused(f"{k}: services_list did not answer ok")
        candidates.append({row["service"] for row in reply.get("services") or []
                           if row.get("worked") is True and row.get("transmit") is True
                           and services.NAME_RE.fullmatch(row.get("service") or "")})
        identities[k] = aw.resolve_addresses(io.api)

    preferred = os.environ.get("GALE_RT_SERVICE")
    reasons = []
    for service in sorted(set.intersection(*candidates), key=lambda sv: (sv != preferred, sv)):
        addresses = {}
        for k, (files, call) in identities.items():
            # Only the first self address is used for sending. No identity file means use the call.
            addr = files[service][0] if service in files else call
            if not 1 <= len(addr) <= AQC_LIMIT or not re.fullmatch(r"[A-Z0-9?]+", addr):
                reason = f"{k}: {service} address is {len(addr)} characters, limit {AQC_LIMIT} per {AQC_RULE}"
                if 1 <= len(addr) <= AQC_LIMIT:
                    reason += ", unsupported character"
                reasons.append(reason)
                break
            addresses[k] = addr
        else:
            for k, io in ios.items():
                io.addr = addresses[k]
                files, call = identities[k]
                others = files[service][1] if service in files else ()
                io.link_addresses = {io.addr, *others}
                if call:
                    io.link_addresses.add(call)
            out(f"follow-on: chose {service}: both stations work and transmit on it and "
                f"both send addresses fit AQC-ALE ({AQC_RULE})")
            return service

    detail = "; ".join(reasons) or "no shared worked service with transmit enabled"
    out(f"REFUSED: follow-on: no service address fits AQC-ALE ({detail})")
    return None


def main():
    argparse.ArgumentParser(description=__doc__).parse_args()

    base = HERE.parent / "local" / "follow-on-leg" / datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    ios = {}
    import station_read

    def out(s):
        try:
            print(aw.mask(str(s)), flush=True)
        except BrokenPipeError:
            pass  # a stopped menu must not interrupt the restore

    try:
        for k in PAIR:
            (base / k).mkdir(parents=True)
            ios[k] = aw.StationIO(k, str(base / k), **station_read.install_of(aw, k))
        service = choose_service(ios, out)
        if service is None:
            return 2
        for k, io in ios.items():
            io.k, io.s = k, {"api": io.port}
        return walk(ios, service, base, out)
    except (Refused, aw._NoService) as e:
        out(f"refused: {e}")
        return 2
    except Exception as e:
        out(f"FAIL follow-on: {type(e).__name__}: {e}")
        return 1
    finally:
        for io in ios.values():
            io.close()


if __name__ == "__main__":
    import leg_stop
    leg_stop.install()
    with mode_table.recording(aw.mask):
        sys.exit(main())
