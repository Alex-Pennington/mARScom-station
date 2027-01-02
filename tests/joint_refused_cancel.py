#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""A refused cancel stops the BBS's routing to the rule's next address (mARScom-network#34), with the real
station controller, on the stand of joint_web11.py.

A's BBS has one rule with two ALE addresses: first X, then joint_web11.OTHER (a made-up station of the net, which
does not run). X sends a message that matches the rule to A over the 5066 link. A's BBS makes the copy to X. X's
s5066-node is stopped (SIGSTOP), the operator of A gives the y for the copy, and the transmission fails because the
far station's node does not answer. Two cases, each on a stand of its own:

  cancel   while the controller has the copy, the operator's cancel is sent and must be refused; after the failure
           no message goes to the second address, A keys nothing more, and the core logs why
  control  no cancel; after the failure the core calls the second address

The real core, station controller (gale_rx.py), PTT gate (gale_key.py), 5066 link program (arq_ctl.py with
s5066-node) and ale-link run on both stations. Simulated, all below the controller: the air, the radios' CAT, PTT
line and sound devices, and X's radio head.

  python3 -I joint_refused_cancel.py --station TREE --link TREE --modem TREE --core appliance-core --bin DIR \
      --web DIST --work DIR [--case cancel] [--case control]

joint_web11.py and joint_web11_lost.py lie beside this file. Without --case both cases run. --work must not exist yet.
--self-check alone: planted facts through the rule, with no stand. Exit 0: every check passes. Exit 1: a check fails.
Exit 2: a case did not run.
"""
import argparse
import hashlib
import json
import os
import pathlib
import signal
import sys
import time
import traceback

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import joint_web11 as t  # noqa: E402
import joint_web11_lost as lost  # noqa: E402

CASES = ("cancel", "control")
REFUSAL = "is already with the transmitter and can be on the air"
# The core's BBS pump thread runs pump() and then sleeps 10 x 100 ms (appliance/src/bbs.cpp.in, Engine::start), and
# next_ale() calls the next address in the first pump that finds the copy "failed" (host/forwarding.inc). So a core
# without the repair makes the second copy about 1 s after the failure. 15 s is at least 10 pumps on a loaded host.
# The control case checks that the second copy does come within this time.
WAIT_S = 15
FAIL_CAP_S = 240  # the failure itself takes about 80 s (the node's confirm and link timeouts, rt_stand.S5066_STAND)

# The checks, in the order the report and the evidence give them.
SETUP_CHECKS = ("the BBS of A routed X's message to the first address",
                "the controller keyed frames of the copy")
REFUSED = "the operator's cancel is refused: the copy is already with the transmitter"
FAILED = "the copy is failed or unacked, with the controller's reason"
NO_SECOND = "no message to the second address"
NO_KEY = "A keys nothing more after the failure"
STOP_LINE = "the core's log names the stop"
CALLED = f"the second address is called within {WAIT_S} s of the failure"


def stop_line(copy):
    return f"the operator asked to cancel {copy}, so the rule's next ALE address is not called"


def judge(case, f):
    """The checks of one case from its facts."""
    rule = {SETUP_CHECKS[0]: f["routed"], SETUP_CHECKS[1]: f["frames of the copy"] > 0}
    if case == "cancel":
        reply = f["cancel reply"]
        rule[REFUSED] = reply.get("ok") is False and REFUSAL in (reply.get("error") or "") \
            and f["state after cancel"] == "written"
    why = f["controller why"]
    rule[FAILED] = f["state"] in ("failed", "unacked") and bool(why) and why in (f["last_error"] or "")
    if case == "cancel":
        rule[NO_SECOND] = not f["to second"]
        rule[NO_KEY] = not f["frames after"] and not f["audio after"]
        rule[STOP_LINE] = any(stop_line(f["copy"]) in x for x in f["core log"])
    else:
        rule[CALLED] = bool(f["to second"])
    return rule


def self_check():
    """Planted facts through the rule, no stand."""
    why = "the far station's node did not respond"
    base = {"routed": True, "frames of the copy": 19, "copy": "QQ9AAA1-3", "state after cancel": "written",
            "cancel reply": {"ok": False, "error": f"QQ9AAA1-3 {REFUSAL}. Wait for its result."},
            "controller why": why, "state": "failed", "last_error": f"ARQ delivery failed: not delivered: {why}",
            "to second": [], "frames after": [], "audio after": [],
            "core log": [f"BBS: routed PLAIN-1: {stop_line('QQ9AAA1-3')}"]}
    old = {**base, "to second": ["QQ9AAA1-4"], "core log": []}

    def failing(case, facts):
        return [k for k, ok in judge(case, facts).items() if not ok]

    seen = {
        "repaired core, cancel: all pass": failing("cancel", base) == [],
        "old core, cancel: first fail is the second address": failing("cancel", old) == [NO_SECOND, STOP_LINE],
        "old core, control: all pass": failing("control", old) == [],
        "control with no second copy: fail": failing("control", base) == [CALLED],
        "a cancel answered ok: fail": REFUSED in failing("cancel", {**base, "cancel reply": {"ok": True}}),
        "keyed after the failure: fail": failing("cancel", {**base, "frames after": [{}]}) == [NO_KEY],
        "no reason from the controller: fail": failing("cancel", {**base, "controller why": ""}) == [FAILED],
    }
    for name, ok in seen.items():
        print(f"{'ok ' if ok else 'NOT'} {name}")
    return 0 if all(seen.values()) else 1


def ok_api(rt_stand, station, **req):
    r = station.api(**req)
    if not r.get("ok"):
        raise rt_stand.StandError(f"{station.call}: {req['cmd']}: {r}")
    return r


def outgoing(station, to, tag):
    return [m for m in station.api(cmd="list", limit=1000).get("messages") or []
            if m.get("direction") == "out" and m.get("to") == to and tag in (m.get("body") or "")]


def send_from(rt_stand, j, station, to, text):
    """joint_web11's send and y, from either station (Joint.send is A's)."""
    sender = t.Joint(j.stand, rt_stand)
    sender.a = station
    return sender.send(to, text)


def y(rt_stand, station, msg_id):
    """The operator's y for a burst already written, on the connection that prepared it."""
    line = rt_stand.Line(station.s["api"])
    try:
        p = line(cmd="key_prepare", msg_id=msg_id)
        if not p.get("ok"):
            raise rt_stand.StandError(f"key_prepare {msg_id}: {p}")
        time.sleep(1)
        r = line(cmd="key_confirm", prepare_id=p["prepare_id"], confirm="Y")
    finally:
        line.close()
    if not r.get("ok"):
        raise rt_stand.StandError(f"the y for {msg_id}: {r}")
    return r


def one_case(args, rt_stand, case, work):
    stand = rt_stand.Stand(args.core, args.bin, args.web, root=os.path.join(work, "stand"))
    os.makedirs(stand.root, exist_ok=True)
    out = {"case": case}
    frozen = None
    try:
        stand.up()
        j = t.Joint(stand, rt_stand)
        j.book()
        ok_api(rt_stand, j.x, cmd="book_put", name=j.a.call, kind="station", call=j.a.call, ale=j.a.call,
               service=j.service)
        j.answer_grant()
        # A's BBS: the rule, then machine mode and routing. No standing grant: each copy waits for the y.
        ok_api(rt_stand, j.a, cmd="route_set", service=j.service, match="UHW", route="ALE WEST",
               ale=f"{j.xaddr},{t.OTHER}")
        ok_api(rt_stand, j.a, cmd="bbs_set", machine_mode="true", routing="true", accept="all", ack="off")
        call = j.call_x()
        if not call.get("ok") or not t.until(
                lambda: any(e.get("to") == j.xaddr and e.get("arq") for e in j.a.ctl({"cmd": "status"}).get("linked") or []),
                90):
            raise rt_stand.StandError(f"no ALE link: {call}")
        first = j.send(j.xaddr, f"JOINT REFUSED FIRST {j.nonce}")
        if (first.get("row") or {}).get("state") != "delivered":
            raise rt_stand.StandError(f"the first message was not delivered: {first}")
        if not t.until(lambda: lost.settled(j.arq(j.a), j.arq(j.x)), 60) or not j.quiet():
            raise rt_stand.StandError(f"the first message's exchange did not complete: {j.arq(j.a).get('tx')}")

        # X's operator sends the traffic: it comes in at A as any message from X does.
        tag = f"ROUTED THEN STOPPED {j.nonce}"
        traffic = f"VZCZC\r\nRR UHWTST DE FARSRC #0041 3291200\r\nBT\r\nUNCLAS\r\n{tag}\r\nBT\r\nNNNN\r\n"
        from_x = send_from(rt_stand, j, j.x, j.a.call, traffic)
        out["X sends"] = from_x
        if (from_x.get("row") or {}).get("state") not in ("sent", "delivered", "acked"):
            raise rt_stand.StandError(f"X's message to A did not go: {from_x}")
        copies = t.until(lambda: [m for m in outgoing(j.a, j.xaddr, tag) if m.get("state") == "written"], 60)
        out["A holds incoming"] = [m for m in j.at(j.a, tag) if m.get("direction") == "in"]
        out["route_list at the copy"] = j.a.api(cmd="route_list")
        if not copies:
            raise rt_stand.StandError(f"A's BBS made no written copy to {j.xaddr}: incoming {out['A holds incoming']}, "
                                      f"BBS {out['route_list at the copy']}")
        copy = copies[0]["id"]
        routed = [r for r in out["route_list at the copy"].get("routed") or [] if r.get("out_id") == copy]
        if outgoing(j.a, t.OTHER, tag):
            raise rt_stand.StandError("a copy to the second address exists before the failure")
        if not t.until(lambda: lost.settled(j.arq(j.a), j.arq(j.x)), 60) or not j.quiet():
            raise rt_stand.StandError(f"the exchange of X's message did not complete: {j.arq(j.a).get('tx')}")
        up, out["link before the y"] = j.link_state()
        if not up:
            raise rt_stand.StandError(f"the 5066 link is not up: {out['link before the y']}")

        frozen = lost.node_pid(args, "b", work)
        if frozen is None:
            raise rt_stand.StandError("X's s5066-node process is not found")
        os.kill(frozen, signal.SIGSTOP)
        out["fault"] = f"SIGSTOP of X's s5066-node, process {frozen}"
        earlier = {q.get("sha256") for q in j.arq(j.a).get("requests") or []}
        core_log = os.path.join(stand.logdir, "a-core.log")
        log_before = len(t.lines(core_log))

        def request():
            mine = [q for q in j.arq(j.a).get("requests") or [] if q.get("sha256") not in earlier]
            return mine[-1] if mine else None

        def keyed_of_copy():
            q = request()
            return q and lost.keyed_after(j.arq(j.a).get("tx") or [], [], q["submitted_at"])[0]

        out["y"] = y(rt_stand, j.a, copy)
        frames = t.until(keyed_of_copy, 60) or []
        if not frames:
            raise rt_stand.StandError(f"the controller keyed nothing for the copy: {j.arq(j.a).get('requests')}")
        facts = {"routed": bool(routed), "frames of the copy": len(frames), "copy": copy}
        if case == "cancel":
            facts["cancel reply"] = j.a.api(cmd="cancel", id=copy)
            facts["state after cancel"] = (j.row(j.a, copy) or {}).get("state")
        if not t.until(lambda: (j.row(j.a, copy) or {}).get("state") in ("failed", "unacked"), FAIL_CAP_S):
            raise rt_stand.StandError(f"the copy did not fail in {FAIL_CAP_S} s: {j.row(j.a, copy)}")
        failed_seen = time.monotonic()
        q = t.until(lambda: (request() or {}).get("answered_at") and request(), 30)
        if not q:
            raise rt_stand.StandError(f"the controller recorded no answer for the copy: {request()}")
        if case == "cancel":
            time.sleep(WAIT_S)
        else:
            second = t.until(lambda: outgoing(j.a, t.OTHER, tag), WAIT_S)
            out["seconds until the second address was called"] = round(time.monotonic() - failed_seen, 1) \
                if second else None
        row = j.row(j.a, copy) or {}
        arq = j.arq(j.a)
        after_frames, after_audio = lost.keyed_after(arq.get("tx") or [], j.keyed()[1], q["answered_at"])
        facts.update({
            "controller why": q.get("why"), "state": row.get("state"), "last_error": row.get("last_error"),
            "to second": [m.get("id") for m in outgoing(j.a, t.OTHER, tag)],
            "frames after": after_frames, "audio after": after_audio,
            "core log": [x for x in t.lines(core_log)[log_before:] if "BBS" in x or copy in x or "cancel" in x],
        })
        out.update({"facts": facts, "row": row, "controller request": q, "A 5066 transmit record": arq.get("tx"),
                    "A PTT gate played": j.keyed()[1], "route_list at the end": j.a.api(cmd="route_list")})
        out["rule"] = judge(case, facts)
    except Exception:
        out["stopped"] = traceback.format_exc()
    finally:
        if frozen:
            try:
                os.kill(frozen, signal.SIGCONT)
            except OSError:
                pass
        stand.close()
        with open(os.path.join(work, "evidence.json"), "w", encoding="utf-8") as f:
            json.dump(out, f, indent=1, default=str)
        print(f"CASE {case}")
        for key in ("stopped", "fault", "seconds until the second address was called"):
            if key in out:
                print(f"  {key}: {out[key]}")
        facts = out.get("facts") or {}
        for key in ("copy", "cancel reply", "state", "last_error", "controller why", "to second", "core log"):
            if key in facts:
                print(f"  {key}: {json.dumps(facts[key], default=str)}")
        for what, ok in (out.get("rule") or {}).items():
            print(f"  {'PASS' if ok else 'FAIL'} {what}")
        print(f"  evidence {os.path.join(work, 'evidence.json')}", flush=True)
    return 2 if "rule" not in out else 0 if all(out["rule"].values()) else 1


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    names = ("station", "link", "modem", "core", "bin", "web", "work")
    for name in names:
        ap.add_argument("--" + name, required=True)
    ap.add_argument("--case", action="append", choices=CASES)
    ap.add_argument("--nice", type=int, default=19)
    if sys.argv[1:] == ["--self-check"]:
        return self_check()
    args = ap.parse_args()
    for name in names:
        setattr(args, name, os.path.abspath(getattr(args, name)))
    os.makedirs(args.work)
    tree = t.assemble(args)
    sys.dont_write_bytecode = True
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    sys.path.insert(0, str(tree / "tests"))
    import rt_stand
    t.FINAL_WAIT_S = 240
    t.move_ports(rt_stand, 20000)
    t.limit_units(rt_stand, args.nice)
    t.map_other(rt_stand)
    for label, path in (("core", args.core), ("gale_rx.py", tree / "tools/gale_rx.py"),
                        ("gale_key.py", tree / "tools/gale_key.py")):
        print(f"sha256 {hashlib.sha256(pathlib.Path(path).read_bytes()).hexdigest()} {label}", flush=True)
    rcs = []
    for case in args.case or CASES:
        work = os.path.join(args.work, case)
        os.makedirs(work)
        rcs.append(one_case(args, rt_stand, case, work))
    print(f"rc={max(rcs)}")
    return max(rcs)


if __name__ == "__main__":
    sys.exit(main())
