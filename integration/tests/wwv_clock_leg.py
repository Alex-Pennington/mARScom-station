#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""T1's WWV clock leg, off the air: the scanner takes a WWV fix and says so, the way it does on a station.

  wwv_clock_leg.py BUILD_DIR OUT_DIR

ale-scan (BUILD_DIR/ale-scan) replays /dev/zero in real time with a plan whose wwv line falls due at once, and a
stand-in for wwv_live (tests/wwv_block_test.py, "--fake-wwv-live") that prints one confirmed CLOCK line, as wwv_live
does when it has a fix. The scanner is asked on its control socket, as the controller asks it (tools/gale_ctl.py
status), until it reads clock "wwv" with a WWV block run and the fix's time; its WWV folder then holds the fix
(clock.json, confirmed). That folder is copied to OUT_DIR/wwv, where the core reads it (appliance-core --wwv-dir), and
a JSON line says what the scanner read. Exit 0 when every check holds, 1 when one does not, 2 on bad use.

The stand-in decodes nothing: whether a real wwv_live finds a fix on the air is the station's, shown by the scanner's
`clock` field (docs/gale-term.md, status) and the health check (tools/ale_health.py). Test-only frequencies.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
WAIT_S = 40          # from ale-scan's start to its status reading the fix
FIX_AGE_MAX_S = 120  # the fix's time against the clock when it was read


def scan_status(sock):
    """The scanner's status on its control socket, as the controller asks it; None when it does not answer."""
    r = subprocess.run([sys.executable, "-I", str(ROOT / "tools" / "gale_ctl.py"), "--control", str(sock), "status"],
                       capture_output=True, text=True, timeout=10)
    try:
        return json.loads(r.stdout)
    except ValueError:
        return None


def leg(build, out):
    import wwv_block_test as w
    from socket_scratch import socket_scratch
    base = os.environ.get("TMPDIR") or None
    work = Path(tempfile.mkdtemp(prefix="wwv.", dir=base))
    socket_dir = None
    fails, seen = [], None
    try:
        plan = w.write_plan(work, 0.75, 2 / 60)
        sock = work / "scan.sock"
        socket_dir = socket_scratch(sock)
        if socket_dir:
            sock = Path(socket_dir.name) / "scan.sock"
        run = w.Run(Path(build), work, plan,
                    ["--control", str(sock), "--wwv-args", f"--state {work / 'runs'} --confirm-on 1"], WAIT_S)
        end = time.monotonic() + WAIT_S
        while time.monotonic() < end and run.p.poll() is None:
            st = scan_status(sock) if sock.exists() else None
            if st and st.get("clock") == "wwv" and (st.get("wwv_blocks") or 0) >= 1 and st.get("last_wwv_unix"):
                seen = st
                break
            time.sleep(0.5)
        run.p.terminate()
        run.wait(15)
        if seen is None:
            fails.append("the scanner's status never read clock wwv with a WWV block run in "
                         f"{WAIT_S} s; its last lines: " + " | ".join(l for _, l in run.lines[-4:]))
        else:
            age = time.time() - float(seen["last_wwv_unix"])
            if not -5 <= age <= FIX_AGE_MAX_S:
                fails.append(f"status last_wwv_unix is {age:.0f} s from now, want 0 to {FIX_AGE_MAX_S}")
        cj = work / "wwv" / "clock.json"
        try:
            fix = json.loads(cj.read_text())
        except (OSError, ValueError) as ex:
            fix = None
            fails.append(f"no readable clock.json in the scanner's WWV folder: {ex}")
        if fix is not None:
            if fix.get("confirmed") is not True:
                fails.append("clock.json is not confirmed")
            if abs(time.time() - float(fix.get("t_unix", 0))) > FIX_AGE_MAX_S:
                fails.append(f"clock.json t_unix {fix.get('t_unix')} is not within {FIX_AGE_MAX_S} s of now")
            dest = Path(out) / "wwv"
            dest.mkdir(parents=True, exist_ok=True)
            for f in (work / "wwv").iterdir():
                if f.is_file():
                    shutil.copy2(f, dest / f.name)
        print(json.dumps({"clock": seen and seen.get("clock"), "wwv_blocks": seen and seen.get("wwv_blocks"),
                          "last_wwv_unix": seen and seen.get("last_wwv_unix"), "fix": fix}))
    finally:
        if socket_dir:
            socket_dir.cleanup()
        shutil.rmtree(work, ignore_errors=True)
    for f in fails:
        print("FAIL:", f, file=sys.stderr)
    print("PASS" if not fails else "FAIL")
    return 1 if fails else 0


def main():
    if len(sys.argv) != 3 or not (Path(sys.argv[1]) / "ale-scan").exists():
        print(__doc__.split("\n\n")[0], file=sys.stderr)
        return 2
    return leg(Path(sys.argv[1]), sys.argv[2])


if __name__ == "__main__":
    sys.exit(main())
