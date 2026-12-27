"""Stop a station menu and its legs. Only the menu's own process group may be signalled."""
import concurrent.futures
import contextlib
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import time

STATIONS = ("gangleri", "har")
SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
REMOTE = """
import json, os, sys, time
sys.path.insert(0, os.path.abspath("tools"))
from agent_walk import CTL_SOCK, line_call

station, action = sys.argv[2:]
if station == "gangleri":
    # Use the same sockets as step0_keyed. Send only the readback fields to saga.
    path = "/run/gale-key/unkey.sock" if action == "unkey" else "/run/gale-key/key.sock"
    result = line_call(path, {"cmd": action}, timeout=4)
    print(json.dumps({k: result.get(k) for k in ("ok", "keyed", "lines", "ptt_port")}))
else:
    # Har's DRAWS unit has no gale-key. The controller can defer release
    # until the end of a send. Never treat acceptance as an idle readback.
    end = time.monotonic() + 5
    while True:
        status = line_call(CTL_SOCK, {"cmd": "status"}, timeout=3)
        radios = [r for r in status["radios"] if r.get("transmit") is True]
        if status.get("ok") is not True or not radios:
            sys.exit(1)
        if action == "unkey":
            for radio in radios:
                claim = radio.get("claim")
                if claim is not None:
                    reply = line_call(CTL_SOCK, {"cmd": "release", "claim": claim["claim"]}, timeout=3)
                    if reply.get("ok") is not True:
                        sys.exit(1)
            print(json.dumps({"ok": True}))
            break
        idle = all(r.get("radioKeyed") is False and "claim" in r and r["claim"] is None for r in radios)
        if idle or time.monotonic() >= end:
            print(json.dumps({"ok": True, "idle": idle}))
            break
        time.sleep(.2)
"""


def station(st, action):
    try:
        result = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=4", st,
                                 f"cd ~/greybeard-ale && python3 -I - leg-stop {st} {action}"],
                                input=REMOTE, text=True, capture_output=True, timeout=10, check=True)
        rep = json.loads(result.stdout)
        if isinstance(rep, dict) and rep.get("ok") is True:
            if action == "unkey":
                return None
            if st == "har":
                return None if rep.get("idle") is True else "har: PTT or controller claim still active"
            lines = rep.get("lines")
            if (rep.get("keyed") is False and rep.get("ptt_port") == "held"
                    and isinstance(lines, dict) and lines.get("rts") is False and lines.get("dtr") is False):
                return None
            return f"{st}: PTT release unconfirmed (keyed or lines not low)"
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return f"{st}: PTT {action} unavailable"


def both(action):
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(STATIONS)) as pool:
        return [error for error in pool.map(lambda st: station(st, action), STATIONS) if error]


def install():
    """CLI only. Drop before unwinding any of the leg's existing restores."""
    def interrupt(sig, frame):
        for other in SIGNALS:
            signal.signal(other, signal.SIG_IGN)
        for error in both("unkey"):
            print(error, file=sys.stderr)
        raise SystemExit(128 + sig)

    for sig in SIGNALS:
        signal.signal(sig, interrupt)


def legs():
    # Check the whole host, including legs outside this run. Never kill another owner's leg.
    for cmd in Path("/proc").glob("[0-9]*/cmdline"):
        try:
            args = cmd.read_bytes().split(b"\0")
        except (FileNotFoundError, ProcessLookupError):
            continue
        except OSError:
            yield f"cannot inspect PID {cmd.parent.name}"
            continue
        if not args or not os.path.basename(args[0]).startswith(b"python"):
            continue
        for arg in args[1:]:
            name = os.path.basename(os.fsdecode(arg))
            if name.endswith("_leg.py") and not name.startswith("test_"):
                yield f"{name} PID {cmd.parent.name}"
                break


def share_lock():
    # Leave a reference queued on the supervisor socket. Even if the entire
    # group exits, the flock lasts through verification. Never unkey a run
    # we were still waiting behind.
    with socket.socket(fileno=int(os.environ["GALE_MENU_SOCKET"])) as sock:
        socket.send_fds(sock, [b"L"], [int(os.environ["GALE_STATION_LOCK_FD"])])


def supervise(command):
    """Run the menu with its run record (tools/run_record.py). The record is sent last: the stations are safe by then,
    and this process holds no lock."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import run_record
    menu = run_record.Menu(command, STATIONS, out=run_record.note)
    previous = {sig: signal.getsignal(sig) for sig in SIGNALS}
    try:
        code = supervise_menu(command, menu.env())
    finally:                    # supervise_menu takes the signals for the menu only
        for sig, handler in previous.items():
            signal.signal(sig, signal.SIG_DFL if handler is None else handler)
    return menu.end(code)


def supervise_menu(command, extra):
    import test_slot
    if test_slot._prctl(test_slot._PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0):
        raise OSError("cannot supervise station legs")
    pending = False

    def stop(sig, frame):
        nonlocal pending
        pending = True

    for sig in SIGNALS:
        signal.signal(sig, stop)
    owner, sender = socket.socketpair()
    with owner, sender:
        sender.set_inheritable(True)
        env = dict(os.environ, GALE_MENU_SOCKET=str(sender.fileno()), GALE_MENU_PARENT=str(os.getpid()), **extra)
        child = subprocess.Popen(command, env=env, process_group=0, close_fds=False)
        sender.close()
        while not pending:
            try:
                rc = child.wait(timeout=.1)
                if not pending:
                    return rc
            except subprocess.TimeoutExpired:
                pass

        # Bash defers traps during command substitutions. Signal the whole
        # group, including the nested matrix shell and the active Python leg.
        with contextlib.suppress(ProcessLookupError):
            os.killpg(child.pid, signal.SIGTERM)
        owner.setblocking(False)
        with contextlib.suppress(BlockingIOError):
            if owner.recv(1, socket.MSG_PEEK):
                # Also cover a wedged leg or a signal during interpreter startup.
                for error in both("unkey"):
                    print(error, file=sys.stderr)

        failures = []
        deadline = time.monotonic() + 30
        while True:
            try:
                pid, status = os.waitpid(-1, os.WNOHANG)
            except ChildProcessError:
                break
            if pid == child.pid:
                child.returncode = os.waitstatus_to_exitcode(status)
            if not pid:
                if time.monotonic() >= deadline:
                    failures.extend(legs())
                    failures.append("menu cleanup timed out")
                    test_slot.kill_group(child.pid)
                    test_slot.reap_descendants()
                    break
                time.sleep(.05)
        # Losing the ssh client does not cancel a remote systemd job.
        import station_read
        for st in STATIONS:
            failures.extend(station_read.busy(st)[1])
        failures.extend(both("status"))
        failures.extend(legs())
        if failures:
            print("STOP UNCONFIRMED: " + ", ".join(failures), file=sys.stderr)
            return 5
        print("stopped: no station legs, PTT released on gangleri and har", file=sys.stderr)
        return 130


if __name__ == "__main__":
    if sys.argv[1:] == ["share-lock"]:
        share_lock()
    elif sys.argv[1:] == ["unkey"]:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import test_slot
        if test_slot.inherited_station() is None:
            sys.exit("REFUSED: unkey requires the station lock")
        failures = both("unkey") + both("status")
        if failures:
            sys.exit("STOP UNCONFIRMED: " + ", ".join(failures))
    else:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import run_record
        run_record.enabled = True
        sys.exit(supervise(sys.argv[1:]))
