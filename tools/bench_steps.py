#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""bench-steps: the BENCH and PTT LINE steps, made by the engineering kiosk (scripts/test-menu.sh) through
the core's step_prepare and step_confirm. Alex, 2026-12-04: BENCH and PTT LINE leave the operator kiosk's
STEPS screen for the engineering kiosk; the core and the station controller keep both steps. The script
gives the y and the typed answer itself, and the controller records the step as agent-attested. It ends
in one exit code and asks nothing.

  python3 -I tools/bench_steps.py [both]     the bench key, then the PTT line
  python3 -I tools/bench_steps.py bench      the bench key alone
  python3 -I tools/bench_steps.py ptt-line   the PTT line alone, on the last bench key
  python3 -I tools/bench_steps.py ptt-line-clear   clears the PTT line step: the TX light did not show

On the station, from its checkout, as the station user, as tools/ptt_timing.py runs (tools/step0_keyed.py
has the shared parts). Nothing here keys: the bench key is gale-key's, ordered by the station controller
on the step's y, under every gate it keeps (the dummy-load interlock, EMCON).

bench, in order:
  1. The station's files: the radio table's transmitting row keyed by gale-key (a radio head keys itself,
     and the bench step does not apply there), and the service's table (the opted-in Step 0 service; it
     transmits). No SDR of the station's own is needed: nothing is measured.
  2. The preconditions, exit 2 at the first that fails: DUMMY LOAD confirmed in the core's steps;
     gale-key ok, not keyed, PTT port held, lines low, EMCON off, its dummy-load interlock holding.
  3. The bench step's prepare through the core (step_prepare bench, in the service), checked as
     tools/ldg_tune_walk.py checks it (open_tx_gate): the bench step, the service, the 1000 Hz tone for
     5 s, and DUMMY LOAD confirmed again.
  4. step_confirm with the bench step's answer (the y) after the arming time. A signal, an error or no
     answer within the tone and 60 s sends the unkey and waits for "keyed": false (exit 5 when it does
     not come).
  5. The core's steps reads the bench row done.
ptt-line, in order:
  1. The station's own report of the bench key, from the core's steps: the bench row done, its key
     ended keyed with PTT off sent, on the PTT line in use (steps' ptt). Else exit 2.
  2. The PTT line step's prepare through the core (step_prepare ptt_line): the PTT line step, its typed
     answer IT KEYED.
  3. step_confirm with IT KEYED after the arming time. The controller writes its PTT_CONFIRMED marker,
     attested by an agent.
  4. The core's steps reads the PTT line row done, on the line in use.
ptt-line-clear, in order (nothing keys; it only takes a permission away):
  1. step_prepare ptt_line_clear, then step_confirm with CLEAR after the arming time. The root approver
     removes PTT_CONFIRMED, for both lines, also when no step is recorded.
  2. The core's steps reads the PTT line row not done, with no marker. Else the clear failed.

Exit: 0 done; 1 failed (the key ran or the answer was given, and the step is not done); 2 refused before
anything keyed or was written; 3 driver error (a socket); 5 PTT off not confirmed.
No output names a call, an address or a frequency.
"""
import argparse
import os
import signal
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import ldg_tune_walk as walk  # noqa: E402
import step0_keyed as s0  # noqa: E402

NAME = "bench-steps"
TONE_S = 5.0
CONFIRM_SLACK_S = 60.0 - TONE_S
PTT_STEP = "ptt_line"
PTT_PHRASE = "IT KEYED"
CLEAR_STEP = "ptt_line_clear"
CLEAR_PHRASE = "CLEAR"


class PlainSession(walk.StepSession):
    """A step session whose prepare names the step alone: the PTT line step takes no service."""

    def prepare_plain(self, step):
        return walk._lines_call(self.f, {"cmd": "step_prepare", "step": step})


class StationIO(s0.StationIO):
    def step_session(self):
        return PlainSession(walk.CoreSteps(self.core_addr))


def rows(io):
    """The core's steps rows ({} when they cannot be read)."""
    try:
        r = io.steps()
    except s0.Driver as e:
        raise s0.Refused(str(e)) from None
    st = r.get("steps") if isinstance(r, dict) and r.get("ok") is True else None
    return st if isinstance(st, dict) else {}


def bench(io, facts, out=print):
    """The bench step: prepare, the gate, the y, and the bench row read done after. Raises Refused before
    the y (the prepare is cancelled), Failed, Driver, PttUnconfirmed or Interrupted after it."""
    sess = None
    prep = None
    try:
        s0.preconditions(io, facts, out)
        sess = io.bench_session()
        try:
            prep = sess.prepare(walk.STEP, facts["service"])
        except (OSError, ValueError) as e:
            raise s0.Driver(f"the core's step_prepare did not answer ({type(e).__name__})") from None
        try:
            walk.open_tx_gate(prep, io.steps(), TONE_S, service=facts["service"])
        except walk.GateRefused as e:
            raise s0.Refused(str(e)) from None
        out(f"PASS pre bench prepare: the bench step, {facts['service']}, {walk.TONE_HZ} Hz for {TONE_S:g} s")
        io.sleep(s0.ARM_S)
        with s0.Signals():
            c = walk.Confirmer(sess, prep["prepare_id"], prep["confirm"]["phrase"])
            prep = None  # the y is given: from here the abort path, not a cancel
            c.start()
            try:
                if not c.done.wait(TONE_S + CONFIRM_SLACK_S):
                    raise s0.Failed("the bench step's key did not answer")
                rep = c.reply
                if c.error or not isinstance(rep, dict):
                    raise s0.Driver(f"the bench step's confirm did not answer ({c.error or 'no reply'})")
                if rep.get("ok") is not True or rep.get("exit") != 0 or rep.get("unkey") != "sent":
                    if rep.get("exit") == walk.GALE_KEY_EXIT_UNKEY:
                        raise s0.PttUnconfirmed(s0.PTT_UNCONFIRMED)
                    raise s0.Failed("the bench key did not end clean: "
                                    f"{rep.get('error') or rep.get('reason') or rep.get('exit')}")
            except (s0.Failed, s0.Driver, s0.Interrupted):
                s0.abort(io, out)
                raise
    except s0.Refused:
        if sess is not None and prep is not None and prep.get("prepare_id"):
            try:
                sess.cancel(prep["prepare_id"])
            except (OSError, ValueError):
                pass
        raise
    finally:
        if sess is not None:
            sess.close()
    keyed_s = rep.get("keyed_s") if isinstance(rep.get("keyed_s"), (int, float)) else None
    out(f"PASS key: the bench key ended clean, PTT off sent ({keyed_s} s keyed)")
    b = rows(io).get("bench") or {}
    if b.get("ok") is not True:
        raise s0.Failed(f"the core's steps does not read the bench step done: {b.get('why') or 'no bench row'}")
    out("PASS bench: the core's steps reads the bench step done")
    return keyed_s


def bench_report(st):
    """The station's own report of the bench key, from the steps rows: (ok, detail). The PTT line step is
    answered on it, as the operator kiosk's question said: PTT on the line in use, played whole, PTT off
    sent."""
    b = st.get("bench") if isinstance(st.get("bench"), dict) else {}
    ptt = st.get("ptt")
    if b.get("ok") is not True:
        return False, f"the bench step is not done: {b.get('why') or 'no bench row'}"
    if b.get("result") != "keyed" or b.get("unkey") != "sent":
        return False, "the last bench key did not end keyed with PTT off sent"
    if not ptt or b.get("ptt") != ptt:
        return False, "the last bench key was not on the PTT line in use"
    return True, f"the bench key ended keyed, PTT off sent, on the line in use ({b.get('keyed_s')} s keyed)"


def ptt_line(io, out=print):
    """The PTT line step, on the station's own report of the bench key. Raises Refused before the answer
    (the prepare is cancelled), Failed or Driver after it."""
    ok, detail = bench_report(rows(io))
    if not ok:
        raise s0.Refused(detail)
    out(f"PASS pre bench report: {detail}")
    sess = None
    prep = None
    try:
        try:
            sess = io.step_session()
            prep = sess.prepare_plain(PTT_STEP)
        except (OSError, ValueError) as e:
            raise s0.Driver(f"the core's step_prepare did not answer ({type(e).__name__})") from None
        if not isinstance(prep, dict) or prep.get("ok") is not True or not prep.get("prepare_id"):
            raise s0.Refused("the PTT line step's prepare was refused: "
                             f"{(prep or {}).get('error') or (prep or {}).get('reason') or 'no prepare_id'}")
        c = prep.get("confirm") if isinstance(prep.get("confirm"), dict) else {}
        step = c.get("step", prep.get("step"))
        phrase = c.get("phrase", prep.get("phrase"))
        if step != PTT_STEP or phrase != PTT_PHRASE:
            raise s0.Refused("the prepare is not the PTT line step's, or its typed answer is not IT KEYED")
        out("PASS pre PTT line prepare: the PTT line step, typed answer IT KEYED")
        io.sleep(s0.ARM_S)
        pid = prep["prepare_id"]
        prep = None  # the answer is given: from here nothing is cancelled
        try:
            rep = sess.confirm(pid, PTT_PHRASE)
        except (OSError, ValueError) as e:
            raise s0.Driver(f"the PTT line step's confirm did not answer ({type(e).__name__})") from None
        if not isinstance(rep, dict) or rep.get("ok") is not True:
            raise s0.Failed("the PTT line step was refused: "
                            f"{(rep or {}).get('error') or (rep or {}).get('reason') or 'no answer'}")
    except s0.Refused:
        if sess is not None and prep is not None and prep.get("prepare_id"):
            try:
                sess.cancel(prep["prepare_id"])
            except (OSError, ValueError):
                pass
        raise
    finally:
        if sess is not None:
            sess.close()
    st = rows(io)
    p = st.get("ptt_line") if isinstance(st.get("ptt_line"), dict) else {}
    if p.get("ok") is not True or not st.get("ptt") or p.get("ptt") != st.get("ptt"):
        raise s0.Failed(f"the core's steps does not read the PTT line done on the line in use: "
                        f"{p.get('why') or 'no PTT line row'}")
    out(f"PASS PTT line: the core's steps reads it done (PTT {p.get('ptt')}, attested {p.get('attested') or '?'})")


def ptt_line_clear(io, out=print):
    """Clears the PTT line step, for both lines. Returns only when the core's steps reads no PTT line step;
    else raises Refused, Failed or Driver, and an earlier step can still be recorded."""
    sess = None
    try:
        try:
            sess = io.step_session()
            prep = sess.prepare_plain(CLEAR_STEP)
        except (OSError, ValueError) as e:
            raise s0.Driver(f"the core's step_prepare did not answer ({type(e).__name__})") from None
        if not isinstance(prep, dict) or prep.get("ok") is not True or not prep.get("prepare_id"):
            raise s0.Refused("the clear of the PTT line step was refused: "
                             f"{(prep or {}).get('error') or (prep or {}).get('reason') or 'no prepare_id'}")
        c = prep.get("confirm") if isinstance(prep.get("confirm"), dict) else {}
        if c.get("step", prep.get("step")) != CLEAR_STEP or c.get("phrase", prep.get("phrase")) != CLEAR_PHRASE:
            try:
                sess.cancel(prep["prepare_id"])
            except (OSError, ValueError):
                pass
            raise s0.Refused("the prepare is not the clear of the PTT line step")
        io.sleep(s0.ARM_S)
        try:
            rep = sess.confirm(prep["prepare_id"], CLEAR_PHRASE)
        except (OSError, ValueError) as e:
            raise s0.Driver(f"the clear of the PTT line step did not answer ({type(e).__name__})") from None
        if not isinstance(rep, dict) or rep.get("ok") is not True:
            raise s0.Failed("the clear of the PTT line step was refused: "
                            f"{(rep or {}).get('error') or (rep or {}).get('reason') or 'no answer'}")
    finally:
        if sess is not None:
            sess.close()
    p = rows(io).get("ptt_line")
    if not isinstance(p, dict) or p.get("ok") is not False or p.get("written"):
        raise s0.Failed("the core's steps does not read the PTT line step as not made")
    out("PASS PTT line cleared: the core's steps reads it not made")


def run(o, io, facts_fn=s0.station_facts, out=print):
    done = []
    if o.what == "ptt-line-clear":
        try:
            ptt_line_clear(io, out)
        except (s0.Refused, s0.Failed, s0.Driver) as e:
            out("THE PTT LINE STEP IS NOT CLEARED. Switch the radio off. Do not transmit.")
            code = (s0.EXIT_REFUSED if isinstance(e, s0.Refused) else
                    s0.EXIT_DRIVER if isinstance(e, s0.Driver) else s0.EXIT_FAIL)
            return s0.finish(NAME, code, f"failed: {e}", out)
        return s0.finish(NAME, s0.EXIT_OK, "done: PTT line cleared", out)
    try:
        if o.what in ("both", "bench"):
            facts = facts_fn(need_sdr=False)
            try:
                bench(io, facts, out)
            except s0.Interrupted:
                # Again, as Station Setup does: bench() sends no unkey for a Ctrl+C that comes while it still starts the
                # key, and a second Ctrl+C can have ended its wait. No signal ends this one.
                old = {n: signal.signal(n, lambda *_: None) for n in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
                try:
                    s0.abort(io, out)
                finally:
                    for n, handler in old.items():
                        signal.signal(n, handler)
                raise
            done.append("bench")
        if o.what in ("both", "ptt-line"):
            ptt_line(io, out)
            done.append("PTT line")
    except s0.Refused as e:
        if done:
            return s0.finish(NAME, s0.EXIT_FAIL, f"failed: after {', '.join(done)}: {e}", out)
        return s0.finish(NAME, s0.EXIT_REFUSED, f"refused: {e}", out)
    except s0.PttUnconfirmed as e:
        return s0.finish(NAME, s0.EXIT_PTT, str(e), out)
    except s0.Failed as e:
        return s0.finish(NAME, s0.EXIT_FAIL, f"failed: {e}", out)
    except s0.Driver as e:
        return s0.finish(NAME, s0.EXIT_DRIVER, f"driver: {e}", out)
    except s0.Interrupted as e:
        return s0.finish(NAME, s0.EXIT_FAIL, f"interrupted ({e}): unkey sent, gale-key not keyed", out)
    return s0.finish(NAME, s0.EXIT_OK, f"done: {', '.join(done)}", out)


def main(argv=None, io=None, **kw):
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument("what", nargs="?", default="both", choices=("both", "bench", "ptt-line", "ptt-line-clear"))
    return run(ap.parse_args(argv), io or StationIO(), **kw)


if __name__ == "__main__":
    sys.exit(main())
