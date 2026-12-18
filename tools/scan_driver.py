#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""The station controller's side of the scanner, the RSP2's driver (Data link;
docs/station-controller.md, "The scanner: the RSP2's driver").

gale-rx serves these requests on its control socket and gives the scanner its orders on the
scanner's own socket (src/control_socket.h: one text line, one JSON line back):

  scan_status, scan_hold, scan_release, scan_record, scan_trim, scan_identity, services_on

No request names a radio: the receiver is the radio table's row driven by ale-scan, found by the
plan or channel the request names. No frequency crosses to the caller. Nothing here writes CAT or
keys: the scanner only receives. A request that must ask the scanner is answered from a thread
(handle() returns ("thread", fn)), so the controller's loop never waits on the scanner.
"""
import json
import os
import socket
import subprocess
import threading
import time

import scan_set

SCAN_DRIVER = "ale-scan"  # the radio table's driver name for the scanner
POLL_S = 2.0
CUE_POLL_S = 0.25  # the cues are asked for this often: a call heard must move a transceiver within the call
CUE_FRESH_S = 5.0  # a cue whose word is older than this is not acted on (a restart, a backlog)
ASK_TIMEOUT_S = 3.0
MAX_SECONDS = 900
DEFAULT_HOLD_S = 600
# The scanner's unit, the station user's own (deploy/stations/*.map: unit user ale-scan.service). Its launcher starts
# ale-scan with --services, the services worked when it starts (scripts/ale_scan_gangleri.sh), and ale-scan refuses a
# plan naming any other with these words (src/ale_scan.cpp load_plan). A table installed after the scanner started is
# such a service: the scanner is restarted, and its launcher builds the same scan set from the tables and the list.
SCANNER_UNIT = "ale-scan.service"
NOT_STARTED_WITH = "is not one this scanner was started with"
RESTART_TIMEOUT_S = 60


def restarts_for(error):
    """True when the scanner's refusal of a plan is a service it was not started with: a restart takes it."""
    return NOT_STARTED_WITH in str(error or "")


class Refused(Exception):
    """A request refused; the message names the rule and carries no frequency."""


def utc(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t)) if t else None


def ask_line(path, line, timeout=ASK_TIMEOUT_S):
    """One text line to the scanner's socket, one JSON object back: (reply, None) or (None, why)."""
    buf = b""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as c:
            c.settimeout(timeout)
            c.connect(path)
            c.sendall(line.encode() + b"\n")
            end = time.monotonic() + timeout
            while b"\n" not in buf and len(buf) < 1 << 20:
                c.settimeout(max(0.01, end - time.monotonic()))
                chunk = c.recv(65536)
                if not chunk:
                    break
                buf += chunk
        r = json.loads(buf.split(b"\n", 1)[0])
    except FileNotFoundError:
        return None, "no scanner socket (is ale-scan running with --control?)"
    except OSError as e:
        return None, type(e).__name__
    except ValueError:
        return None, "the answer is not JSON"
    if not isinstance(r, dict):
        return None, "the answer is not an object"
    return r, None


def no_frequencies(v):
    """The scanner's reply with every frequency field taken out (keys khz, *_khz, *_hz)."""
    if isinstance(v, dict):
        return {k: no_frequencies(x) for k, x in v.items()
                if not (k == "khz" or k.endswith("_khz") or k.endswith("_hz"))}
    if isinstance(v, list):
        return [no_frequencies(x) for x in v]
    return v


def plan_channels(path):
    """{(service, label): window} from a built plan's window and chan lines (1-based windows)."""
    windows, chans = [], {}
    with open(path, encoding="utf-8") as f:
        for ln in f:
            t = ln.split()
            if not t or t[0].startswith("#"):
                continue
            if t[0] == "window":
                windows.append({int(round(float(x))) for x in t[2:]})
            elif t[0] == "chan" and len(t) >= 4 and t[2] != "-":
                chans[int(round(float(t[1])))] = (t[3], t[2])
    out = {}
    for hz, key in chans.items():
        for i, w in enumerate(windows, 1):
            if hz in w:
                out[key] = i
    return out


class ScanDriver:
    """The scanner's state as the controller sees it, and the requests on it. runner: gale-rx's
    Runner (tables, radios, log, local_dir, conf)."""

    def __init__(self, runner):
        self.r = runner
        self.lock = threading.Lock()
        self.last = None  # the scanner's last good status reply, frequencies taken out
        self.reachable = False
        self.why = "not asked yet"
        self.polled_at = self.last_ok_at = 0.0
        self.on = None  # the services on, read at start (scan_set.read_on)
        # The plan the scanner last took an order for: it runs the old plan, and says so in its
        # status, until it swaps between visits. None until an order is taken.
        self.ordered = None
        self.cues = []  # fresh cues from the scanner, for the controller's loop (take_cues)

    # -- where things are
    def socket_path(self):
        return self.r.conf.get("scanner-socket") or f"/run/user/{os.getuid()}/ale-scan.sock"

    def station_dir(self):
        return os.path.dirname(self.r.local_dir())

    def radio(self):
        """The radio table's name for the receiver the scanner drives, or None."""
        return next((n for n, row in sorted(self.r.radios.items())
                     if row["driver"] == SCAN_DRIVER and row["receive"]), None)

    def load_on(self):
        try:
            self.on = scan_set.read_on(self.r.tables, self.station_dir())
        except OSError:
            self.on = scan_set.worked(self.r.tables)

    def service_on(self, svc):
        """True while svc is worked and on: the FT-897D's schedule and park follow the same list."""
        if self.on is None:
            self.load_on()
        return svc in self.on

    # -- the cue: calls to this station heard while scanning (MIL-STD-188-141B A.5.5.3.2; src/scan_cue.h)
    def cue_thread(self):
        """Ask the scanner for its cues every CUE_POLL_S and hand each fresh one to the controller's loop
        (take_cues). The first answer only sets where to start: cues kept from before are not acted on."""
        seq = None
        while not self.r.stop:
            rep, _ = ask_line(self.socket_path(), f"cues {seq or 0}", timeout=1.0)
            if rep is not None and rep.get("ok") is True and isinstance(rep.get("seq"), int):
                now = time.time()
                if seq is not None and rep["seq"] >= seq:
                    fresh = [c for c in rep.get("cues") or [] if isinstance(c, dict)
                             and isinstance(c.get("unix"), (int, float)) and now - c["unix"] <= CUE_FRESH_S]
                    if fresh:
                        with self.lock:
                            self.cues += fresh
                seq = rep["seq"]
            time.sleep(CUE_POLL_S)

    def take_cues(self):
        with self.lock:
            out, self.cues = self.cues, []
        return out

    def cycle_s(self):
        """The scan cycle Ts the scanner reports (its status's cycle_s), or None."""
        last = self.snapshot()[0]
        v = (last or {}).get("cycle_s")
        return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0 else None

    # -- the poll
    def poll_thread(self):
        while not self.r.stop:
            self.poll_once()
            time.sleep(POLL_S)

    def poll_once(self):
        rep, why = ask_line(self.socket_path(), "status")
        now = time.time()
        with self.lock:
            self.polled_at = now
            if rep is not None and rep.get("ok") is True:
                self.last, self.reachable, self.why, self.last_ok_at = no_frequencies(rep), True, "", now
            else:
                self.reachable = False
                self.why = f"the scanner did not answer ({why or rep.get('error', 'refused')})"

    def snapshot(self):
        with self.lock:
            return dict(self.last) if self.last else None, self.reachable, self.why, self.polled_at, self.last_ok_at

    def scanned(self):
        last = self.snapshot()[0]
        return list(last.get("services") or []) if last else []

    # -- requests
    def handle(self, req):
        """The reply now, or ("thread", fn) for one that asks the scanner. Raises Refused."""
        cmd = req.get("cmd")
        if cmd == "scan_status":
            return self.status()
        if self.radio() is None:
            raise Refused(self.r.radios_why or "no radio on this station is driven by ale-scan")
        fn = {"scan_hold": self.hold, "scan_release": self.release, "scan_record": self.record,
              "scan_trim": self.trim, "scan_identity": self.identity, "services_on": self.services_on}[cmd]
        checked = fn(req)  # the checks run here, at once; the order runs in a thread
        return ("thread", checked)

    def status(self):
        last, reachable, why, polled, ok_at = self.snapshot()
        name = self.radio()
        scanned = list(last.get("services") or []) if last else []
        if last is not None and not reachable:
            last["stale"] = True
        receivers = []
        if name is not None:
            receivers.append({"radio": name, "driver": SCAN_DRIVER, "reachable": reachable, "why": why,
                              "polled_at": utc(polled), "last_ok_at": utc(ok_at), "services": scanned,
                              "scanner": last})
        on = self.on if self.on is not None else scan_set.worked(self.r.tables)
        svcs = {}
        for s in sorted(self.r.tables):
            t = self.r.tables[s]
            w = bool(t["worked"])
            entry = {"worked": w, "on": w and s in on, "scanned": s in scanned, "why": ""}
            if t["receive"]["trim"]:
                entry["trim"] = "on" if scan_set.trim_on(self.station_dir(), s) else "off"
            if entry["on"] and not entry["scanned"]:
                entry["why"] = why if not reachable else "not in the plan the scanner runs now"
            svcs[s] = entry
        return {"ok": True, "receivers": receivers, "services": svcs}

    def table(self, req):
        if "world" in req and "service" not in req:
            req = dict(req, service=req["world"])
        svc = req.get("service")
        if svc not in self.r.tables:
            shown = svc if isinstance(svc, str) and scan_set.services.NAME_RE.match(svc) else "(not a service name)"
            raise Refused(f"no table for service `{shown}`")
        return svc, self.r.tables[svc]

    @staticmethod
    def seconds(req, default=None):
        v = req.get("seconds", default)
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 < v <= MAX_SECONDS:
            raise Refused(f"seconds is above 0 and at most {MAX_SECONDS}")
        return v

    def running_plan(self):
        last = self.snapshot()[0]
        if not last or not last.get("plan"):
            raise Refused("the scanner has not said which plan it runs")
        return last["plan"]

    def channel_window(self, svc, label):
        """The window of the running plan that holds channel label of service svc."""
        if not isinstance(label, str) or not label:
            raise Refused("a channel is named by its label")
        plan = self.running_plan()
        if svc not in self.scanned():
            raise Refused(f"service {svc} is not scanned now")
        try:
            chans = plan_channels(os.path.join(scan_set.scan_dir(self.station_dir()), os.path.basename(plan)))
        except OSError:
            raise Refused(f"plan {plan} is not one the controller built") from None
        if (svc, label) not in chans:
            others = [s for s, lab in chans if lab == label]
            raise Refused(f"channel `{label}` is a {others[0]} channel, not {svc}" if others
                          else f"channel `{label}` is not an {svc} channel")
        return chans[(svc, label)]

    def order(self, line, post=None):
        """A function, run in a thread, that gives the scanner one order and builds the reply."""
        def run():
            rep, why = ask_line(self.socket_path(), line)
            if rep is None:
                return {"ok": False, "reason": f"the scanner did not answer ({why})"}
            if rep.get("ok") is not True:
                return {"ok": False, "reason": str(rep.get("error") or "the scanner refused")}
            out = post(rep) if post else rep
            out.setdefault("ok", True)
            out["radio"] = self.radio()
            self.poll_once()
            return no_frequencies(out)
        return run

    def hold(self, req):
        secs = self.seconds(req, DEFAULT_HOLD_S)
        if "channel" in req:
            svc, _ = self.table(req)
            window = self.channel_window(svc, req["channel"])
        else:
            plan, window = req.get("plan"), req.get("window")
            if not isinstance(plan, str) or isinstance(window, bool) or not isinstance(window, int) or window < 1:
                raise Refused("scan_hold names plan and window (1-based), or channel and service")
            if plan != self.running_plan():
                raise Refused(f"plan {plan} is not scanned now")
        return self.order(f"hold {window} {secs:g}", lambda rep: {"order": "hold", "window": window, "seconds": secs})

    def release(self, req):
        plan = req.get("plan")
        if plan is not None and plan != self.running_plan():
            raise Refused(f"no receiver scans plan {plan}")
        return self.order("release", lambda rep: {"released": [self.radio()]})

    def record(self, req):
        secs = self.seconds(req)
        svc, _ = self.table(req)
        label = req.get("channel")
        self.channel_window(svc, label)
        return self.order(f"record {label} {secs:g}",
                          lambda rep: {"order": "record", "channel": label, "seconds": secs})

    def identity(self, req):
        svc, t = self.table(req)
        if not t["keying"]["identity_file"]:
            raise Refused(f"service {svc} keys without a call: it has no identity file")
        return self.order("reload-identity", lambda rep: {"service": svc, "own": rep.get("own", []),
                                                          "listen_only": rep.get("listen_only"),
                                                          "own_error": rep.get("own_error")})

    def trim(self, req):
        svc, t = self.table(req)
        on = req.get("on")
        if not isinstance(on, bool):
            raise Refused("on is true or false")
        if not t["receive"]["trim"]:
            raise Refused(f"service {svc} has no trim")
        before = scan_set.trim_on(self.station_dir(), svc)
        scan_set.write_trim(self.station_dir(), svc, on)
        run = self.rebuild()

        def done():
            out = run()
            if out.get("ok") is False:
                scan_set.write_trim(self.station_dir(), svc, before)
                return out
            return {"ok": True, "service": svc, "trim_active": on, "radio": out.get("radio"),
                    "plan": out.get("plan"), "why": out.get("why", "")}
        return done

    def services_on(self, req):
        """The list and the rescan together: for a station with a scanner (the controller's own
        services_on takes the list alone when none is fitted)."""
        names, undo = self.set_on(req)
        return self.rescan(names, undo)

    def set_on(self, req):
        """The operator's list, checked and kept: the file and the list the receive schedule follows.
        Returns the names and an undo that puts the list back as it was. Raises Refused. No scanner
        is needed."""
        try:
            names = scan_set.check_on(self.r.tables, req.get("on"))
        except scan_set.ScanError as e:
            raise Refused(str(e)) from None
        # What a failed rebuild puts back: the list as it was, and the file as it was (or no file),
        # whether or not the list had been read yet.
        before = self.on
        path = os.path.join(scan_set.scan_dir(self.station_dir()), scan_set.ON_FILE)
        try:
            with open(path, encoding="utf-8") as f:
                was = f.read()
        except FileNotFoundError:
            was = None
        scan_set.write_on(self.station_dir(), names)
        self.on = names
        self.r.log("services-on", on=",".join(names))

        def undo():
            if was is None:
                try:
                    os.unlink(path)
                except FileNotFoundError:
                    pass
            else:
                scan_set.write_private(path, was)
            self.on = before
        return names, undo

    def rescan(self, names, undo):
        """A function, run in a thread: order the scanner onto the new list; a refusal undoes it."""
        run = self.rebuild()

        def done():
            out = run()
            if out.get("ok") is False:
                undo()
                return out
            return {"ok": out.get("ok", True), "on": names, "scanned": out.get("scanned", []),
                    "radio": out.get("radio"), "plan": out.get("plan"), "why": out.get("why", "")}
        return done

    def rebuild(self):
        """A function, run in a thread: build the scan set from the tables as they stand and order
        the scanner onto it. In a net slot nothing is switched: the launcher takes the list at
        the slot's end."""
        def run():
            try:
                r = scan_set.build(self.r.tables, self.station_dir(), on=self.on,
                                   channel_tables=getattr(self.r, "channel_tables", None))
            except scan_set.ScanError as e:
                return {"ok": False, "reason": str(e)}
            except OSError as e:
                return {"ok": False, "reason": f"the scan plan cannot be written ({type(e).__name__})"}
            name = os.path.basename(r["plan"])
            if r["mode"] == "net":
                return {"ok": True, "radio": self.radio(), "plan": self.running_plan_or_none(),
                        "scanned": self.scanned(), "why": "a net slot runs: the change is taken at the slot's end"}
            # Already there only when the scanner runs it and no other plan it took is pending: an
            # off then an on within one cycle must be ordered again (the plan of the off is pending).
            if name == self.running_plan_or_none() and self.ordered in (None, name):
                return {"ok": True, "radio": self.radio(), "plan": name, "scanned": r["scanned"], "why": ""}
            rep, why = ask_line(self.socket_path(), f"plan {name}")
            if rep is None:  # not running: the launcher builds the same scan set when it starts
                self.ordered = None  # what it runs then is what it reports
                self.r.log("scan-set", plan=name, scanned=",".join(r["scanned"]), summary=r["summary"],
                           why="the scanner did not answer: kept for its start")
                return {"ok": True, "radio": self.radio(), "plan": name, "scanned": [],
                        "why": f"the scanner did not answer ({why}): it scans this when it starts"}
            if rep.get("ok") is not True:
                err = str(rep.get("error") or "the scanner refused the plan")
                self.r.log("scan-plan-refused", plan=name, scanned=",".join(r["scanned"]), error=err)
                if not restarts_for(err):
                    return {"ok": False, "reason": err}
                why = self.restart_scanner()
                self.r.log("scanner-restart", ok=not why, plan=name, scanned=",".join(r["scanned"]),
                           error=why or None, why=err)
                if why:
                    return {"ok": False, "reason": f"{err}; the scanner could not be restarted to take it: {why}"}
                self.ordered = None  # the launcher builds this scan set at its start; what it runs then is reported
                self.poll_once()
                return {"ok": True, "radio": self.radio(), "plan": name, "scanned": r["scanned"],
                        "why": "the scanner was started without a service on the list: it is restarted, and scans "
                               "this when it is up"}
            self.ordered = name
            self.r.log("scan-set", plan=name, scanned=",".join(r["scanned"]), summary=r["summary"])
            self.poll_once()
            return {"ok": True, "radio": self.radio(), "plan": name, "scanned": r["scanned"],
                    "why": "the scanner takes the plan between visits"}
        return run

    def restart_scanner(self):
        """systemctl --user restart the scanner's unit; "" or why not. Run from the rescan's thread."""
        sc = getattr(self.r, "systemctl_bin", None)
        argv = [(sc() if callable(sc) else None) or "systemctl", "--user", "restart", SCANNER_UNIT]
        try:
            p = subprocess.run(argv, capture_output=True, text=True, timeout=RESTART_TIMEOUT_S)
        except (OSError, subprocess.TimeoutExpired) as e:
            return type(e).__name__
        return "" if p.returncode == 0 else f"exit {p.returncode}: {(p.stderr or p.stdout).strip()[-200:]}"

    def running_plan_or_none(self):
        last = self.snapshot()[0]
        return last.get("plan") if last else None
