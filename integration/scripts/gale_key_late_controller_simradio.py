#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""The simulated radio of test_gale_key_late_controller_qemu.py --sender core-route-simradio (station #148): the far
side of gale-rx only. It runs inside the throwaway VM, as the station user, started by the guest half
(gale_key_late_controller_guest.py), and it is its own process.

  python3 -I gale_key_late_controller_simradio.py --tests EXTRACT/tests --tools EXTRACT/tools

It is the FT-897D CAT simulator the T1 stand uses, started the way the stand starts it:
  - the class is tests/test_gale_rx.py FakeFT897 (:536), taken from that file word for word by its syntax tree (the
    module is not imported: at import it builds the example station tree, tests/test_gale_rx.py:60, which needs files
    the VM does not have);
  - the call is tests/rt_stand.py:637, FakeFT897(freq=..., mode=0x01, eeprom=front_end_image()), with
    front_end_image taken word for word from tests/rt_stand.py:883-892. The stand's freq is park_dial_hz() of its own
    made-up service fixture (tests/rt_stand.py:307-309), which the VM does not install; here it is FakeFT897's own
    default, the made-up PARK_HZ (tests/test_gale_rx.py:78);
  - the helpers the class names are the repo's: gale_rx.bcd_freq and gale_rx.freq_bcd are radio_drivers' own
    (tools/gale_rx.py:160-161 imports them from tools/radio_drivers.py:358-368), band_change, band_stack_model and
    shifted are tests/ft897_fake.py's.

It prints one line, {"sim_pid": PID, "pty": PATH}, and then holds the pty until its stdin ends or gives any line.
gale-rx opens PATH as its CAT port (a pty is taken as the CAT port only under --test-fakes, tools/gale_rx.py:672-676).
It writes no file, no record and no result, and decides no check. It keys nothing: it is a pty, and the simulator
answers CAT frames only (F7, the TX status, answers "not transmitting", tests/test_gale_rx.py FakeFT897._handle).
"""
import ast
import json
import os
import select
import sys
import threading
import time
import tty
import types


def node_source(path, name):
    """The source text of the top-level class, function or assignment `name` in the file at path."""
    text = open(path, encoding="utf-8").read()
    for n in ast.parse(text).body:
        if isinstance(n, (ast.ClassDef, ast.FunctionDef)) and n.name == name:
            return ast.get_source_segment(text, n)
        if isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == name for t in n.targets):
            return ast.get_source_segment(text, n)
    raise SystemExit(f"{name} is not a top-level name of {path}")


def main():
    argv = sys.argv[1:]
    tests = argv[argv.index("--tests") + 1]
    tools = argv[argv.index("--tools") + 1]
    sys.path[:0] = [tools, tests]
    import radio_drivers  # noqa: E402  (tools/radio_drivers.py: bcd_freq, freq_bcd)
    import ft897_fake     # noqa: E402  (tests/ft897_fake.py: band_change, band_stack_model, shifted)
    ns = {"os": os, "select": select, "threading": threading, "time": time, "tty": tty,
          "gale_rx": types.SimpleNamespace(bcd_freq=radio_drivers.bcd_freq, freq_bcd=radio_drivers.freq_bcd),
          "band_change": ft897_fake.band_change, "band_stack_model": ft897_fake.band_stack_model,
          "shifted": ft897_fake.shifted}
    rx_tests = os.path.join(tests, "test_gale_rx.py")
    exec(node_source(rx_tests, "PARK_HZ"), ns)  # noqa: S102  (the repo's own text, shipped from this checkout)
    exec(node_source(rx_tests, "FakeFT897"), ns)  # noqa: S102
    exec(node_source(os.path.join(tests, "rt_stand.py"), "front_end_image"), ns)  # noqa: S102
    radio = ns["FakeFT897"](freq=ns["PARK_HZ"], mode=0x01, eeprom=ns["front_end_image"]())
    try:
        print(json.dumps({"sim_pid": os.getpid(), "pty": radio.path}), flush=True)
        sys.stdin.readline()  # any line, or the end of stdin, ends the simulator
    finally:
        radio.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
