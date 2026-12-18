#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""radio_identify: the station's radio check, read only. The radio the station's files say is fitted answers
CAT, it is the model those files name, and its frequency and mode read back.

  radio_identify.py --cat [--radio-table PATH] [--draws-unit UPSTREAM_ENV]

Station values come from the station's own files, as gale-rx reads them: gale-rx.conf and the gale-rx unit's
Environment= lines (gale_rx.load_conf, HOST_ENV), then the radio table they name (gale_rx.load_radio_table) and
the radio gale-rx drives by CAT in it (gale_rx.cat_radio_of). The flags only override those.

  driver gale-rx     --cat, in the engineering take-over (gale-rx stopped; tools/eng_direct.py e2): the CAT port
                     opened here, its family driver from the row's spec (tools/eng_direct.py open_cat), one read.
                     Without --cat it fails: the radio is read only in the take-over.
  driver draws-unit  radio_head.DrawsUnit.identify: rigctld on the unit's Pi, under its transmit lock. The model
                     rigctld runs must be the Pi station.env's RIG_MODEL, and named radio_head.UNIT_MODEL.

One line out, and the exit code: 0 "PASS ..." with the radio, its model and the mode; 1 "FAIL <reason>". It
asks nothing, keys nothing, tunes nothing and prints no frequency. A 5-byte Yaesu has no identity command in
its opcode chart (FT-897D Operating Manual EH012M105, printed p.65), so its model is the data file's: the check
proves that radio answers that family's read.
"""
import argparse
import os
import shlex
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import gale_rx  # noqa: E402
import radio_drivers  # noqa: E402
import radio_head  # noqa: E402
import radio_mode  # noqa: E402

UNIT = "gale-rx.service"


class Fail(Exception):
    pass


def unit_env(unit=UNIT, run=subprocess.run):
    """{VAR: value} from the unit's Environment= lines (systemctl show), or {} when systemd cannot say."""
    try:
        p = run(["systemctl", "show", unit, "-p", "Environment", "--value"], capture_output=True, text=True,
                timeout=5, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return {}
    if p.returncode != 0:
        return {}
    out = {}
    try:
        words = shlex.split(p.stdout)
    except ValueError:
        return {}
    for w in words:
        k, sep, v = w.partition("=")
        if sep:
            out[k] = v
    return out


def station_conf(env=None):
    """gale-rx's settings as the running unit has them: gale-rx.conf, then the unit's own HOST_ENV values."""
    conf = gale_rx.load_conf(gale_rx.private_dir())
    env = unit_env() if env is None else env
    for key, var in gale_rx.HOST_ENV.items():
        if var in env:
            conf[key] = env[var].strip()
    return conf


def check_unit(name, row, upstream_env, unit=None):
    u = unit or radio_head.DrawsUnit(upstream_env)
    try:
        got = u.identify()
    except (radio_drivers.CatError, radio_drivers.Refused) as e:
        raise Fail(str(e))
    if got["env_model"] is None:
        raise Fail("the unit's station.env names no RIG_MODEL")
    if got["caps_model"] != got["env_model"]:
        raise Fail(f"rigctld runs Hamlib model {got['caps_model']}, the unit's station.env names {got['env_model']}: "
                   "restart rigctld-draws on the unit")
    if got["caps_name"] != radio_head.UNIT_MODEL:
        raise Fail(f"rigctld runs a {got['caps_name']}, the 857Draws unit is a {radio_head.UNIT_MODEL}")
    lo, hi = row["freq_range_hz"]
    if not lo <= got["hz"] <= hi:
        raise Fail("the dial read back outside the radio row's freq_range_hz")
    mode = radio_mode.DIG if got["mode"] == radio_head.DATA_MODE else got["mode"]
    return f"PASS {name}: {got['caps_name']} (Hamlib model {got['caps_model']}, as station.env names) answers CAT; mode {mode}"


def check_cat(name, row, drv):
    """The radio read on its CAT port directly (in the engineering take-over, gale-rx is stopped): the driver is
    the data file's family opened with the row's spec, so the model is the data file's; the mode must be one it
    names and the dial inside the row's freq_range_hz."""
    spec = row["spec"]
    try:
        hz, mode = drv.read()
    except (radio_drivers.CatError, radio_drivers.Refused) as e:
        raise Fail(f"the radio did not answer CAT: {e}")
    if not isinstance(mode, str) or not mode or mode.startswith("RAW"):
        raise Fail(f"the radio's mode did not read back as a mode its data file names ({mode!r})")
    lo, hi = row["freq_range_hz"]
    if not lo <= hz <= hi:
        raise Fail("the dial read back outside the radio row's freq_range_hz")
    return f"PASS {name}: {spec['model']} ({spec['family']}, {row['driver_file']}) answers CAT on its port; mode {mode}"


def run(a, env=None):
    conf = station_conf(env)
    table = a.radio_table or conf["radio-table"]
    try:
        radios = gale_rx.load_radio_table(table, gale_rx.table_owner_uid())
    except gale_rx.Refused as e:
        raise Fail(f"the radio table is refused: {e}")
    name = gale_rx.cat_radio_of(radios)
    if name is None:
        raise Fail("the radio table names no radio driven by CAT (driver gale-rx or draws-unit)")
    row = radios[name]
    if row["driver"] == gale_rx.UNIT_DRIVER:
        return check_unit(name, row, os.path.expanduser(a.draws_unit or conf["draws-upstream-env"]))
    if not a.cat:
        raise Fail("the radio driven by CAT is read only in the engineering take-over: --cat (test-menu e2)")
    import eng_direct
    try:
        drv = eng_direct.open_cat(conf, row)
    except (eng_direct.Refused, eng_direct.Driver) as e:
        raise Fail(str(e))
    try:
        return check_cat(name, row, drv)
    finally:
        drv.close()


def main(argv=None, env=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--radio-table", help="the radio table (default: gale-rx's radio-table)")
    ap.add_argument("--draws-unit", metavar="UPSTREAM_ENV", help="the unit's upstream.env (default: draws-upstream-env)")
    ap.add_argument("--cat", action="store_true",
                    help="read the radio on its CAT port directly (the engineering take-over)")
    a = ap.parse_args(argv)
    try:
        print(run(a, env))
        return 0
    except Fail as e:
        print(f"FAIL {e}")
        return 1
    except Exception as e:  # noqa: BLE001  one line, exit 1
        print(f"FAIL {type(e).__name__}: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
