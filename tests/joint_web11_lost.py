#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""What the operator reads when a message on the 5066 link is not confirmed (mARScom-web#11, on the stand of
joint_web11.py). The rule that each case checks, not the present words:

  frames of the message were keyed, and X did not confirm it  -> the operator's text has no "not keyed"
  nothing of the message was keyed                            -> the operator's text has "not keyed"

Each case is a stand of its own: link to X up, one message delivered, then the fault, then A sends. The fault of
timeout, break, killed and emcon: X's s5066-node is stopped (SIGSTOP), so X's controller still hears A's frames and X
answers none. The fault of notx: A's 5066 transmitter (the appa modem) is stopped; this stand's 5066 frames then go
as audio through gale-key (arq_audio), not on s5066-channel.

  --case KIND:HOW   KIND timeout (only wait), break (A ends the ALE link), killed (A's s5066-node is killed),
                    emcon (A's operator sets EMCON on), notx (A's transmitter does not run); HOW non-arq (transport non-arq: the controller puts it on
                    the link by itself) or core (no transport: the core itself asks for ARQ). Repeatable.

--self-check alone: planted records through the reader and the rule, with no stand.

Exit 0: the rule holds in every case. Exit 1: it does not. Exit 2: a case did not run.

The other arguments are joint_web11.py's. The only addition to the station code is a log of the bytes that
the controller's SIS server writes, appended to the stand's own copy of sis.py.
"""
import argparse
import datetime
import json
import os
import pathlib
import signal
import subprocess
import sys
import threading
import time
import traceback

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import joint_web11 as t  # noqa: E402

TAP = '''
# joint_web11_lost: a record of the bytes written to each SIS client, nothing changed.
_send_unlogged = Server._send


def _send_logged(self, c, data):
    body = bytes(data)[5:]
    if body and body[0] in (S_UNIDATA_REQUEST_CONFIRM, S_UNIDATA_REQUEST_REJECTED, S_MANAGEMENT_MSG_INDICATION):
        import json as _json
        import time as _time
        with open(%r, "a") as f:
            f.write(_json.dumps({"at": _time.time(), "len": len(data), "hex": bytes(data).hex()}) + "\\n")
    return _send_unlogged(self, c, data)


Server._send = _send_logged
'''


def settled(a, x):
    """The exchange of the message before is complete, from both controllers' status.arq: nothing with the node, no
    frame ordered or on the air, and X has received the ACK that A ordered after X's confirmation (DATA-ACK)."""
    if any(q.get("state") == "with the node" for q in a.get("requests") or []):
        return False
    for arq in (a, x):
        if (arq.get("test_hold") or {}).get("held"):
            return False
        for e in arq.get("tx") or []:
            if e.get("state") is not None or e.get("result") not in ("sent", "refused", "cancelled"):
                return False
            if e.get("ptt_on") and not e.get("done_at"):
                return False
    confirmed = [r["at"] for r in a.get("rx") or [] if r.get("type") == "DATA-ACK"]
    if not confirmed:
        return False
    acks = [e.get("ordered_at") or e["at"] for e in a.get("tx") or [] if e.get("result") == "sent"
            and e["at"] >= confirmed[-1] and any(f.get("type") == "ACK-ONLY" for f in e.get("frames") or [])]
    return bool(acks) and any(r.get("type") == "ACK-ONLY" and r["at"] >= acks[-1] for r in x.get("rx") or [])


def keyed_after(tx, played, submitted):
    """What was keyed for the message submitted at `submitted` (the controller's own stamp): each frame keyed whose
    order came after it, and each 5066 audio that started after it."""
    start = datetime.datetime.fromisoformat(submitted.replace("Z", "+00:00")).timestamp()
    frames = [e for e in tx if (e.get("result") == "sent" or e.get("ptt_on") or e.get("key_at"))
              and (e.get("ordered_at") or e["at"]) >= submitted]
    audio = [x for x in played if "arq-" in x and json.loads(x).get("start", 0) >= start]
    return frames, audio


def judge(kind, state, texts, frames, audio):
    keyed = bool(frames or audio)
    rule = {"the message is not shown as delivered": state not in (None, "delivered", "acked"),
            **{f'{name}: {"no " if keyed else ""}"not keyed"': bool(text) and ("not keyed" in text) != keyed
               for name, text in texts.items()}}
    rule["nothing was keyed" if kind == "notx" else "frames were keyed"] = keyed != (kind == "notx")
    return rule


def self_check():
    """Planted records through the reader and the rule, no stand. The times are those of the run of 2027-01-01."""
    def at(sec):
        return f"2027-01-01T22:55:{sec}Z"

    def tx(ordered, kind, done=True):
        return {"at": at(ordered), "ordered_at": at(ordered), "ptt_on": at(ordered), "result": "sent", "state": None,
                "frames": [{"type": kind}], **({"done_at": at(ordered)} if done else {})}

    submitted, words = at("13.020"), {"row last_error": "not keyed: not delivered: this station did not transmit"}
    ack, data = tx("08.907", "ACK-ONLY"), tx("13.500", "DATA-ONLY")
    a = {"rx": [{"type": "DATA-ACK", "at": at("08.285")}], "tx": [ack]}
    x = {"rx": [{"type": "ACK-ONLY", "at": at("11.815")}]}
    seen = {}
    for name, planted, want in (("the ACK-ONLY ordered before the submit: PASS", [ack], True),
                                ("a frame ordered after the submit: FAIL", [ack, data], False)):
        rule = judge("notx", "failed", words, *keyed_after(planted, [], submitted))
        seen[f"{name} (got {'PASS' if all(rule.values()) else 'FAIL'})"] = all(rule.values()) is want
    late = json.dumps({"start": datetime.datetime.fromisoformat(at("14.000").replace("Z", "+00:00")).timestamp(),
                       "args": ["keyed/arq-1-1.wav"]})
    seen["5066 audio started after the submit: FAIL"] = not all(
        judge("notx", "failed", words, *keyed_after([ack], [late], submitted)).values())
    seen["settled: the exchange complete"] = settled(a, x)
    seen["not settled: the ACK not yet ordered"] = not settled({**a, "tx": []}, x)
    seen["not settled: the ACK on the air"] = not settled({**a, "tx": [tx("08.907", "ACK-ONLY", done=False)]}, x)
    seen["not settled: X has not received the ACK"] = not settled(a, {"rx": []})
    for name, ok in seen.items():
        print(f"{'ok ' if ok else 'NOT'} {name}")
    return 0 if all(seen.values()) else 1


def node_pid(args, side, work):
    mark = f"{work}/stand/{side}/priv/s5066-node-"
    for line in subprocess.run(["ps", "-eo", "pid,args"], capture_output=True, text=True).stdout.splitlines():
        pid, _, cmd = line.strip().partition(" ")
        if cmd.startswith(os.path.join(args.bin, "s5066-node") + " ") and mark in cmd:
            return int(pid)
    return None


def one_case(args, rt_stand, kind, how, work, tapfile):
    stand = rt_stand.Stand(args.core, args.bin, args.web, root=os.path.join(work, "stand"), arq_audio=kind == "notx")
    os.makedirs(stand.root, exist_ok=True)
    out = {"case": f"{kind}:{how}"}
    frozen = None
    try:
        stand.up()
        j = t.Joint(stand, rt_stand)
        j.book()
        j.answer_grant()
        call = j.call_x()
        if not call.get("ok") or not t.until(
                lambda: any(e.get("to") == j.xaddr and e.get("arq") for e in j.a.ctl({"cmd": "status"}).get("linked") or []),
                90):
            raise rt_stand.StandError(f"no ALE link: {call}")
        first = j.send(j.xaddr, f"JOINT LOST FIRST {j.nonce}")
        if (first.get("row") or {}).get("state") != "delivered":
            raise rt_stand.StandError(f"the first message was not delivered: {first}")
        up, out["link before"] = j.link_state()
        if not up:
            raise rt_stand.StandError(f"the 5066 link is not up: {out['link before']}")
        # The event, not a time: the first message's exchange is over, and then nothing moves.
        if not t.until(lambda: settled(j.arq(j.a), j.arq(j.x)), 60) or not j.quiet():
            raise rt_stand.StandError(f"the first message's exchange did not complete: {j.arq(j.a).get('tx')}")
        # stand roots are named work/stand; the node's config sits under it
        if kind == "notx":
            unit = stand.units.name(j.a.kind("appa"))
            subprocess.run(["systemctl", "--user", "stop", unit], check=True, capture_output=True, timeout=60)
            out["fault"] = f"stopped {unit}"
        else:
            frozen = node_pid(args, "b", work)
            if frozen is None:
                raise rt_stand.StandError("X's s5066-node process is not found")
            os.kill(frozen, signal.SIGSTOP)
            out["fault"] = f"SIGSTOP of X's s5066-node, process {frozen}"
        played_before = len(j.keyed()[1])
        earlier = {q.get("sha256") for q in j.arq(j.a).get("requests") or []}
        x_rx = len(j.arq(j.x).get("rx") or [])
        tap_before = len(t.lines(tapfile))
        core_log = os.path.join(stand.logdir, "a-core.log")
        log_before = len(t.lines(core_log))
        stop = threading.Event()
        acted = {}

        def act():
            # Once frames of this message are keyed, end the wait in the case's way.
            def keyed_now():
                mine = [q for q in j.arq(j.a).get("requests") or [] if q.get("sha256") not in earlier]
                return mine and keyed_after(j.arq(j.a).get("tx") or [], [], mine[-1]["submitted_at"])[0]

            if not t.until(lambda: keyed_now() or stop.is_set(), 60) or stop.is_set():
                return
            time.sleep(6)
            acted["at"] = rt_stand.utc(time.time()) if hasattr(rt_stand, "utc") else time.time()
            if kind == "break":
                acted["reply"] = j.a.api(cmd="ale_call_release", claim=call["claim"])
            elif kind == "killed":
                pid = node_pid(args, "a", work)
                os.kill(pid, signal.SIGKILL)
                acted["reply"] = f"SIGKILL {pid}"
            elif kind == "emcon":
                acted["reply"] = j.a.api(cmd="emcon", on="Y")

        worker = threading.Thread(target=act, daemon=True)
        if kind not in ("timeout", "notx"):
            worker.start()
        text = f"JOINT LOST {kind.upper()} {how.upper()} {j.nonce}"
        started = time.monotonic()
        sent = j.send(j.xaddr, text, **({"transport": "non-arq"} if how == "non-arq" else {}))
        out["seconds until the row was final"] = round(time.monotonic() - started, 1)
        stop.set()
        if kind not in ("timeout", "notx"):
            worker.join(30)
            out["action"] = acted
        first_row = sent.get("row")
        time.sleep(10)  # a late answer may still change it
        play = j.keyed()[1][played_before:]
        msg = sent.get("id")
        st = j.a.ctl({"cmd": "status"})
        arq = j.arq(j.a)
        sha = None
        replies = [json.loads(x) for x in t.lines(tapfile)[tap_before:]]
        replies = [r for r in replies if text.encode().hex() in r["hex"]]
        wanted = [q for q in arq.get("requests") or [] if q.get("sha256") not in earlier][-1:]
        if not wanted:
            raise rt_stand.StandError("the controller recorded no submit of this message")
        tx = arq.get("tx") or []
        sha = wanted[0].get("sha256") if wanted else None
        burst = (sent.get("key_confirm") or {}).get("burst") or ""
        out.update({
            "text sent": text,
            "send": sent,
            "row after 10 s more": j.row(j.a, msg) if msg else None,
            "row when first final": first_row,
            "A 5066 transmit record": tx,
            "A PTT gate played": play,
            "X controller rx records": (j.arq(j.x).get("rx") or [])[x_rx:],
            "SIS answers (bytes)": replies,
            "status.last": [e for e in st.get("last") or [] if e.get("sha256") == sha],
            "status.arq.requests": wanted,
            "status.arq.refused": arq.get("refused"),
            "status.arq.link_ends": arq.get("link_ends"),
            "status.arq.ale_ends": arq.get("ale_ends"),
            "status.arq.link": arq.get("link"),
            "core log lines": [x for x in t.lines(core_log)[log_before:] if (msg and msg in x) or (burst and burst in x)
                               or "5066" in x or "EMCON" in x],
        })
        # The rule. "Keyed" is the transmit record of this message alone: what was ordered after its submit.
        frames, audio = keyed_after(out["A 5066 transmit record"], out["A PTT gate played"], wanted[0]["submitted_at"])
        row = out["row after 10 s more"] or {}
        events = [x for x in out["core log lines"] if msg and f" {msg}: " in x and ("fail" in x or "not " in x)]
        texts = {"row last_error": row.get("last_error") or "", "core event": events[-1] if events else ""}
        out["keyed"] = {"submitted": wanted[0]["submitted_at"], "frames sent": len(frames), "audio played": len(audio)}
        out["operator reads"] = texts
        out["rule"] = judge(kind, row.get("state"), texts, frames, audio)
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
        print(f"CASE {kind}:{how}")
        for key in ("stopped", "fault", "seconds until the row was final", "action", "keyed", "SIS answers (bytes)",
                    "status.last", "status.arq.requests", "status.arq.refused", "core log lines", "operator reads"):
            if key in out:
                print(f"  {key}: {json.dumps(out[key], default=str)}")
        row = out.get("row after 10 s more") or {}
        print(f"  row: state={row.get('state')} last_error={row.get('last_error')!r}")
        print(f"  X controller rx records: {len(out.get('X controller rx records') or [])}")
        for what, ok in (out.get("rule") or {}).items():
            print(f"  {'PASS' if ok else 'FAIL'} {what}")
        print(f"  evidence {os.path.join(work, 'evidence.json')}", flush=True)
    return 2 if "rule" not in out else 0 if all(out["rule"].values()) else 1


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    names = ("station", "link", "modem", "core", "bin", "web", "work")
    for name in names:
        ap.add_argument("--" + name, required=True)
    ap.add_argument("--case", action="append", required=True)
    ap.add_argument("--nice", type=int, default=19)
    if sys.argv[1:] == ["--self-check"]:
        return self_check()
    args = ap.parse_args()
    for name in names:
        setattr(args, name, os.path.abspath(getattr(args, name)))
    os.makedirs(args.work)
    tree = t.assemble(args)
    tapfile = os.path.join(args.work, "sis-sent.jsonl")
    with open(tree / "tools/sis.py", "a", encoding="utf-8") as f:
        f.write(TAP % tapfile)
    sys.dont_write_bytecode = True
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    sys.path.insert(0, str(tree / "tests"))
    import rt_stand
    t.FINAL_WAIT_S = 240
    t.move_ports(rt_stand, 20000)
    t.limit_units(rt_stand, args.nice)
    t.map_other(rt_stand)
    rcs = []
    for case in args.case:
        kind, how = case.split(":")
        work = os.path.join(args.work, f"{kind}-{how}")
        os.makedirs(work)
        rcs.append(one_case(args, rt_stand, kind, how, work, tapfile))
    print(f"rc={max(rcs)}")
    return max(rcs)


if __name__ == "__main__":
    sys.exit(main())
