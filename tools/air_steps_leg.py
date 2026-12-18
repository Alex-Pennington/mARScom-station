#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Choice 6's bench key and first on-air step: the station's own steps, walked into the dummy load as the
engineering kiosk's e12 makes them (docs/test-procedure.md, "Choice 6: the bench key and the first on-air step").

  python3 -I tools/air_steps_leg.py            on saga: each station in turn, over ssh, from its own checkout
  python3 -I tools/air_steps_leg.py station    on a station, from its checkout: that station's steps

ROADMAP (2026-11-29 16:59Z) walked the bench key and the PTT line once and never the first on-air step. On each
station, through the core's step_prepare and step_confirm, the station controller and gale-key, as an agent attests:
  1. Read only: the core's steps. A radio head (the bench row does not apply there) is not run, with the row's why.
     The service is the station's opted-in Step 0 service: the one table with keying.step0_bench (none, or two,
     refuses before anything keys).
  2. The bench key, then the PTT line (tools/bench_steps.py both, as e12 runs it): DUMMY LOAD confirmed, gale-key
     idle with its dummy-load interlock holding, the 1000 Hz tone for 5 s, PTT off sent, the bench row done; then
     the PTT line step on that key, typed IT KEYED, its row done on the line in use. One key, of 5 s.
  3. The first on-air step. It is made once on a station: gale-key refuses it again once its ON_AIR_ENABLED
     marker is written (tools/gale_key.py), and a station that keys on air holds that marker.
       - Recorded (the core's first_on_air row done): its prepare must be refused as recorded already (gale-key's
         RECORDED), nothing keyed (gale-key not keyed, its lines low, its last key timestamp as before), and the row
         still done. The marker is never cleared.
       - Not recorded: the step walked: the preconditions again, its prepare (the step's typed answer ON AIR, in
         the service), the answer, the key ended with PTT off sent, and the row done. One key, of 5 s.
Keys go only into the dummy load the station's own DUMMY LOAD step confirmed.

Exit 0 pass, 1 fail, 2 refused before anything keyed, 3 driver error. The station side exits 4 when the steps do
not apply there. It asks nothing (ROADMAP 4.1 rule 13), and prints no call, address or frequency.
"""
import argparse
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

PAIR = ("gangleri", "har")
STEP_TITLE = "the bench key and first on-air step"
FIRST = "first_on_air"
FIRST_PHRASE = "ON AIR"   # gale-key's PHRASES["first"]
# gale-key's refusal of the step once it is recorded (tools/gale_key.py Service.plan, kind first); the core and the
# station controller pass it on. tests/test_air_steps_leg.py reads gale_key.py to keep this the same.
RECORDED = "the first on-air key is already recorded on this station"
TONE_S = 5.0
NOT_APPLICABLE = 4        # the station side's exit when the steps do not apply on that station
CHECKOUT = "~/greybeard-ale"


# ---- the station side -----------------------------------------------------------------------------------------

def gk_reading(io):
    """(keyed, lines high, last key timestamp) from gale-key's status, read only."""
    st = io.gale_key_status() or {}
    lines = st.get("lines") if isinstance(st.get("lines"), dict) else {}
    used = st.get("last_key_ns")
    return st.get("keyed") is True, bool(lines.get("rts") or lines.get("dtr")), used


def first_recorded(io, facts, out):
    """The first on-air step, recorded: offered again it is refused, and nothing keys. Raises s0.Failed."""
    import bench_steps
    import step0_keyed as s0
    keyed0, high0, used0 = gk_reading(io)
    if keyed0 or high0:
        raise s0.Refused("gale-key is keyed, or a PTT line reads high, before the first on-air step's prepare")
    sess = io.bench_session()
    prep = None
    try:
        try:
            prep = sess.prepare(FIRST, facts["service"])
        except (OSError, ValueError) as e:
            raise s0.Driver(f"the core's step_prepare did not answer ({type(e).__name__})") from None
        if isinstance(prep, dict) and prep.get("ok") is True:
            if prep.get("prepare_id"):
                try:
                    sess.cancel(prep["prepare_id"])
                except (OSError, ValueError):
                    pass
            raise s0.Failed("the first on-air step was offered again on a station where it is recorded (its prepare "
                            "answered ok; cancelled, not answered)")
    finally:
        sess.close()
    why = str((prep or {}).get("error") or (prep or {}).get("reason") or "no reason given")
    if RECORDED not in why:
        raise s0.Failed(f"the first on-air step's prepare was refused, and not as recorded already: {why[:200]}")
    out(f"PASS first on air: recorded, and offered again it is refused: {why[:160]}")
    keyed1, high1, used1 = gk_reading(io)
    if keyed1 or high1 or used0 is None or used1 != used0:
        raise s0.Failed(f"after the refused prepare: gale-key {'keyed' if keyed1 else 'not keyed'}, "
                        f"lines {'high' if high1 else 'low'}, last key timestamp {used0} before and {used1} after")
    out(f"PASS first on air: nothing keyed: gale-key not keyed, lines low, last key timestamp {used1} as before")
    row = bench_steps.rows(io).get(FIRST) or {}
    if row.get("ok") is not True:
        raise s0.Failed(f"the core's steps no longer reads the first on-air step done: {row.get('why') or 'no row'}")
    out(f"PASS first on air: the core's steps still reads it done (attested {row.get('attested') or '?'})")


def first_walk(io, facts, out):
    """The first on-air step, not recorded: walked, its key into the dummy load. Raises as bench_steps.bench."""
    import bench_steps
    import ldg_tune_walk as walk
    import step0_keyed as s0
    s0.preconditions(io, facts, out)
    sess = io.bench_session()
    prep = None
    try:
        try:
            prep = sess.prepare(FIRST, facts["service"])
        except (OSError, ValueError) as e:
            raise s0.Driver(f"the core's step_prepare did not answer ({type(e).__name__})") from None
        if not isinstance(prep, dict) or prep.get("ok") is not True or not prep.get("prepare_id"):
            why = (prep or {}).get("error") or (prep or {}).get("reason") or "no prepare_id"
            prep = None
            raise s0.Refused(f"the first on-air step's prepare was refused: {why}")
        c = prep.get("confirm") if isinstance(prep.get("confirm"), dict) else {}
        is_first = c.get("kind") == "first" or (c.get("kind") == "step" and c.get("step") == FIRST)
        if not is_first or c.get("phrase") != FIRST_PHRASE or c.get("service") != facts["service"]:
            raise s0.Refused(f"the prepare is not the first on-air step's in {facts['service']}, typed answer "
                             f"{FIRST_PHRASE}")
        out(f"PASS pre first on air prepare: the first on-air step, {facts['service']}, typed answer {FIRST_PHRASE}")
        io.sleep(s0.ARM_S)
        with s0.Signals():
            conf = walk.Confirmer(sess, prep["prepare_id"], FIRST_PHRASE)
            prep = None   # the answer is given: from here the abort path, not a cancel
            conf.start()
            try:
                if not conf.done.wait(TONE_S + bench_steps.CONFIRM_SLACK_S):
                    raise s0.Failed("the first on-air step's key did not answer")
                rep = conf.reply
                if conf.error or not isinstance(rep, dict):
                    raise s0.Driver(f"the first on-air step's confirm did not answer ({conf.error or 'no reply'})")
                if rep.get("ok") is not True or rep.get("exit") != 0 or rep.get("unkey") != "sent":
                    if rep.get("exit") == walk.GALE_KEY_EXIT_UNKEY:
                        raise s0.PttUnconfirmed(s0.PTT_UNCONFIRMED)
                    raise s0.Failed("the first on-air key did not end clean: "
                                    f"{rep.get('error') or rep.get('reason') or rep.get('exit')}")
            except (s0.Failed, s0.Driver, s0.Interrupted):
                s0.abort(io, out)
                raise
    except s0.Refused:
        if prep is not None and prep.get("prepare_id"):
            try:
                sess.cancel(prep["prepare_id"])
            except (OSError, ValueError):
                pass
        raise
    finally:
        sess.close()
    out(f"PASS key: the first on-air key ended clean, PTT off sent ({rep.get('keyed_s')} s keyed)")
    row = bench_steps.rows(io).get(FIRST) or {}
    if row.get("ok") is not True:
        raise s0.Failed(f"the core's steps does not read the first on-air step done: {row.get('why') or 'no row'}")
    out(f"PASS first on air: the core's steps reads it done (attested {row.get('attested') or '?'})")


def station_side(io, facts_fn=None, out=print):
    """This station's steps; the exit code."""
    import argparse as ap_
    import bench_steps
    import step0_keyed as s0
    facts_fn = facts_fn or s0.station_facts
    try:
        rows = bench_steps.rows(io)
    except s0.Refused as e:
        return s0.finish(STEP_TITLE, s0.EXIT_REFUSED, f"refused: {e}", out)
    bench = rows.get("bench") if isinstance(rows.get("bench"), dict) else {}
    if bench.get("applies") is False:
        out(f"not run: {bench.get('why') or 'the bench step does not apply on this station'}")
        return NOT_APPLICABLE
    try:
        facts = facts_fn(need_sdr=False)
    except s0.Refused as e:
        return s0.finish(STEP_TITLE, s0.EXIT_REFUSED, f"refused: {e}", out)
    rc = bench_steps.run(ap_.Namespace(what="both"), io, facts_fn=lambda **_kw: facts, out=out)
    if rc != 0:
        return rc
    recorded = (bench_steps.rows(io).get(FIRST) or {}).get("ok") is True
    try:
        if recorded:
            first_recorded(io, facts, out)
        else:
            first_walk(io, facts, out)
    except s0.Refused as e:
        return s0.finish(STEP_TITLE, s0.EXIT_FAIL, f"failed: after bench, PTT line: {e}", out)
    except s0.PttUnconfirmed as e:
        return s0.finish(STEP_TITLE, s0.EXIT_PTT, str(e), out)
    except s0.Failed as e:
        return s0.finish(STEP_TITLE, s0.EXIT_FAIL, f"failed: {e}", out)
    except s0.Driver as e:
        return s0.finish(STEP_TITLE, s0.EXIT_DRIVER, f"driver: {e}", out)
    except s0.Interrupted as e:
        return s0.finish(STEP_TITLE, s0.EXIT_FAIL, f"interrupted ({e}): unkey sent, gale-key not keyed", out)
    return s0.finish(STEP_TITLE, s0.EXIT_OK, "done: bench, PTT line, first on air "
                     f"({'recorded, refused again' if recorded else 'walked'})", out)


# ---- saga -----------------------------------------------------------------------------------------------------

def on_station(station, run=subprocess.run, out=print):
    """The station side, over ssh, from the station's own checkout; its lines go to out as they come. Its exit."""
    argv = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", station,
            f"cd {CHECKOUT} && python3 -I tools/air_steps_leg.py station"]
    try:
        p = run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=600)
    except subprocess.TimeoutExpired:
        out(f"{station}: station steps did not finish within 600 s")
        return 3
    for ln in (p.stdout or "").splitlines():
        out(f"{station}: {ln}")
    if p.returncode == 255:
        out(f"{station}: cannot be asked (ssh exit 255): "
            f"{((p.stderr or '').strip().splitlines() or ['no message'])[-1][:200]}")
        return 3
    return p.returncode


def run(stations=PAIR, side=on_station, out=print):
    """Each station in turn; the exit code. A station where the steps do not apply is not run; none run fails."""
    rc, ran = 0, []
    for st in stations:
        out(f"== {st}: the bench key, the PTT line and the first on-air step, into the dummy load")
        r = side(st, out=out)
        if r == NOT_APPLICABLE:
            out(f"{st}: not run: the steps do not apply there")
            continue
        ran.append(st)
        if r != 0:
            out(f"FAIL {st}: the steps ended with exit {r}")
            rc = rc or (r if r in (2, 3) else 1)
        else:
            out(f"PASS {st}: the bench key, the PTT line and the first on-air step")
    if not ran:
        out("FAIL the steps applied on no station: nothing was walked")
        return 1
    return rc


def step_line(value):
    """The menu's step line for this step's exit (scripts/test-menu.sh leg_step reads the same words)."""
    return {0: "exit 0", 1: "exit 1", 2: "refused (exit 2)", 3: "driver error (exit 3)"}.get(value, f"exit {value}")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="air_steps_leg", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("where", nargs="?", choices=("station",), help="run this station's steps, on the station")
    a = ap.parse_args(argv)
    if a.where == "station":
        import bench_steps
        return station_side(bench_steps.StationIO())
    rc = run()
    print(f"{STEP_TITLE}: {step_line(rc)}")
    return rc


if __name__ == "__main__":
    if "station" not in sys.argv[1:]:  # station_side uses step0_keyed.Signals locally
        import leg_stop
        leg_stop.install()
    sys.exit(main())
