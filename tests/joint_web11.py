#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Joint test of mARScom-web#11: on a live 5066 link to station X, an operator's message for another station, or for
ALL, is refused; a message for X goes on the link and shows "delivered".

The real core, station controller (gale_rx.py), PTT gate (gale_key.py), 5066 link program (arq_ctl.py with
s5066-node) and ale-link run on two stations of tests/rt_stand.py. Simulated, all below the controller: the air
(rt_air.py for bursts and ALE, s5066-channel for the 5066 frames), the radios' CAT, PTT line and sound devices, and
the called station's radio head (a fake Pi).

The trees are arguments, so the same file runs on the old, the repaired and the joined trees:

  python3 -I joint_web11.py --station TREE --link TREE --modem TREE --core appliance-core --bin DIR --web DIST --work DIR

--bin holds m110_lan, m110a_tx_file, ale-link, s5066-node and s5066-channel. --work must not exist yet. Exit 0: every
point passes. Exit 1: a point fails. Exit 2: the stand or the link did not come up, so nothing is shown.
Calls and addresses are the stand's made-up ones.
"""
import argparse
import hashlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import time
import traceback

OTHER = "QQ9CCC3"  # a made-up station that neither station links to
FINAL_WAIT_S = 150
QUIET_S = 3  # short: an idle ALE link ends after Twa, 30 s (MIL-STD-188-141B A.5.5.3.5.2)


def assemble(args):
    """One source tree, as a station has it: the station tree, plus what it lacks of the link and the modem: tools,
    sources and test helpers (the stand takes socket_scratch from the modem)."""
    tree = pathlib.Path(args.work, "tree")
    shutil.copytree(args.station, tree, ignore=shutil.ignore_patterns(".git", ".claude", "__pycache__"))
    for other in (args.link, args.modem):
        for sub in ("tools", "src", "third_party", "tests"):
            for src in pathlib.Path(other, sub).rglob("*"):
                dst = tree / src.relative_to(other)
                if src.is_file() and "__pycache__" not in src.parts and not dst.exists():
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src, dst)
    return tree


def move_ports(rt_stand, offset):
    """The stand on ports and receive groups of its own, so that another session's stand on this host is not met."""
    for s in rt_stand.STATIONS:
        for key in ("api", "web", "rtp", "modem", "ale", "s5066", "s5066rec", "chan"):
            s[key] += offset
        s["group"] = s["group"].replace("239.192.85.", "239.192.185.")
    rt_stand.PORTS = sorted(set().union(*(rt_stand.station_ports(s) for s in rt_stand.STATIONS)))


def limit_units(rt_stand, nice):
    """Every unit of the stand gets a memory limit and the lane's priority: a unit does not inherit the runner's."""
    real = subprocess.run

    class Limited:
        def __getattr__(self, name):
            return getattr(subprocess, name)

        def run(self, argv, *a, **kw):
            if argv and argv[0] == "systemd-run":
                argv = [*argv[:2], "-p", "MemoryMax=1G", "-p", "MemorySwapMax=0", "-p", f"Nice={nice}", *argv[2:]]
            return real(argv, *a, **kw)

    rt_stand.subprocess = Limited()


def map_other(rt_stand):
    """The other station is a real station of the net: the sender's 5066 peer map gives it a node address, as the
    installer writes the map, so its message is refused as "another station", not as an unknown call."""
    build = rt_stand.Station.build

    def with_other(self):
        build(self)
        if self.s["key"] == "a":
            for sv in self.s["services"]:
                with open(self.p("st/local", sv, "peer_5066_addresses.txt"), "a", encoding="utf-8") as f:
                    f.write(f"{OTHER} 0x{rt_stand.THIRD_NODE:07X}\n")

    rt_stand.Station.build = with_other


def until(fn, cap_s, step=0.5):
    end = time.monotonic() + cap_s
    while True:
        try:
            got = fn()
        except (OSError, ValueError, KeyError, TypeError, IndexError):
            got = None
        if got or time.monotonic() >= end:
            return got
        time.sleep(step)


def lines(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read().splitlines()
    except OSError:
        return []


class Joint:
    def __init__(self, stand, rt_stand):
        self.stand, self.rt = stand, rt_stand
        self.a, self.x = stand.st
        self.service = rt_stand.SERVICE
        self.xaddr = rt_stand.address(self.x.s)
        self.nonce = str(int(time.time()) % 100000)

    # -- records
    def arq(self, st):
        return st.ctl({"cmd": "status", "arq": "history"}).get("arq") or {}

    def keyed(self):
        """A's transmit record: the 5066 frames its controller keyed, and every burst its PTT gate played."""
        return ([e for e in self.arq(self.a).get("tx") or [] if e.get("result") == "sent"],
                lines(self.a.p("aplay.jsonl")))

    def since(self, before):
        tx, play = self.keyed()
        old = {json.dumps(e, sort_keys=True) for e in before[0]}
        return [e for e in tx if json.dumps(e, sort_keys=True) not in old], play[len(before[1]):]

    def quiet(self):
        """Both stations' 5066 records and A's player unchanged for QUIET_S."""
        last, mark = None, time.monotonic()
        end = mark + 120
        while time.monotonic() < end:
            now = json.dumps([self.keyed(), self.arq(self.x).get("tx"), self.arq(self.x).get("rx")], sort_keys=True)
            if now != last:
                last, mark = now, time.monotonic()
            elif time.monotonic() - mark >= QUIET_S:
                return True
            time.sleep(1)
        return False

    def link_state(self):
        """(up, evidence), read from A's controller status alone."""
        st = self.a.ctl({"cmd": "status"})
        arq = self.arq(self.a)
        linked = [e for e in st.get("linked") or [] if e.get("arq")]
        made = [p for p in arq.get("physical") or [] if p.get("state") == "made" and not p.get("ended")]
        link = arq.get("link") or {}
        up = (link.get("to") == self.xaddr and [p.get("to") for p in made] == [self.xaddr]
              and any(e.get("to") == self.xaddr for e in linked))
        return up, {"arq.link": link, "arq.physical": arq.get("physical"), "linked with arq": linked}

    def row(self, st, msg_id):
        r = st.api(cmd="get", id=msg_id)
        return (r.get("messages") or [r.get("message")])[0]

    def at(self, st, text):
        """Every message of st's core that holds text."""
        return [m for m in st.api(cmd="list", limit=1000).get("messages") or [] if text in (m.get("body") or "")]

    def same_link(self, ev):
        """The 5066 link of ev is the one first made: same peer, same ALE claim, made at the same time."""
        return [(p.get("to"), p.get("claim"), p.get("since")) for p in ev.get("arq.physical") or []
                if p.get("state") == "made"]

    # -- the operator
    def book(self):
        """The other station and X in the sender's address book, and what the book then says."""
        for name in (OTHER, self.xaddr):
            r = self.a.api(cmd="book_put", name=name, kind="station", call=name, ale=name, service=self.service)
            if not r.get("ok"):
                raise self.rt.StandError(f"book_put {name}: {r}")
        return self.a.api(cmd="book_resolve", to=f"{OTHER},{self.xaddr}")
    def answer_grant(self):
        """X's operator grants ALE ANSWER, as on STEPS (X is a radio head): without it X answers no call."""
        line = self.rt.Line(self.x.s["api"])
        try:
            p = line(cmd="step_prepare", step="ale_answer", service=self.service)
            if not p.get("ok"):
                raise self.rt.StandError(f"step_prepare ale_answer: {p}")
            time.sleep(1)
            r = line(cmd="step_confirm", prepare_id=p["prepare_id"], confirm="Y", answer=p["confirm"]["phrase"])
        finally:
            line.close()
        if not r.get("ok"):
            raise self.rt.StandError(f"the y for ALE ANSWER: {r}")
        return r

    def call_x(self):
        line = self.rt.Line(self.a.s["api"])
        try:
            p = line(cmd="ale_call_prepare", to=self.xaddr, service=self.service,
                     channel=self.rt.park_channel(self.service))
            if not p.get("ok"):
                return p
            time.sleep(1)
            return line(cmd="ale_call_confirm", prepare_id=p["prepare_id"], confirm="Y")
        finally:
            line.close()

    def send(self, to, text, **more):
        """The operator's send and y. Returns the id and what the core answered at each step, and the final row."""
        out = {"to": to, "text": text, **more}
        r = self.a.api(cmd="send", service=self.service, to=to, prec="R", body=text, **more)
        out["send"] = r
        if not r.get("ok"):
            return out
        out["id"] = msg = r["id"]
        # A y is confirmed only on the connection that prepared it (the core's docs/api.md).
        line = self.rt.Line(self.a.s["api"])
        try:
            deadline = time.monotonic() + 45
            while True:
                p = line(cmd="key_prepare", msg_id=msg)
                # "ID is queued, ..." or "is sending, ...": the core has not written the burst yet.
                if p.get("ok") or not re.search(r"is (queued|sending),", p.get("error", "")) or time.monotonic() >= deadline:
                    break
                time.sleep(0.3)
            out["key_prepare"] = {k: v for k, v in p.items() if k != "prepare_id"}
            confirmed = False
            if p.get("ok"):
                time.sleep(1)
                out["key_confirm"] = line(cmd="key_confirm", prepare_id=p["prepare_id"], confirm="Y")
                confirmed = out["key_confirm"].get("ok")
        finally:
            line.close()
        until(lambda: (self.row(self.a, msg) or {}).get("state") in ("sent", "delivered", "acked", "failed"),
              FINAL_WAIT_S if confirmed else 5)
        out["row"] = self.row(self.a, msg)
        return out

    # -- the cases
    def refused_case(self, to, tag):
        text = f"JOINT WEB11 {tag} {self.nonce}"
        ok_quiet = self.quiet()
        up_before, _ = self.link_state()
        before = self.keyed()
        x_rx = len(self.arq(self.x).get("rx") or [])
        sent = self.send(to, text)
        self.quiet()
        tx, play = self.since(before)
        at_x = self.at(self.x, text)
        x_new_rx = (self.arq(self.x).get("rx") or [])[x_rx:]
        up_after, ev = self.link_state()
        row = sent.get("row") or {}
        reason = row.get("last_error") or (sent.get("key_confirm") or {}).get("error") or ""
        kept = any(m.get("id") == sent.get("id") and m.get("direction") == "out" for m in self.at(self.a, text))
        checks = {
            "link to X up before and after": bool(up_before and up_after),
            "it is the link first made": self.same_link(ev) == self.first_link,
            "records quiet before": ok_quiet,
            "not shown as sent or delivered": row.get("state") not in (None, "sent", "delivered", "acked"),
            "a reason is given": bool(reason.strip()),
            "kept in the sender's outbox": kept,
            "nothing keyed for it (5066 frames)": not tx,
            "nothing keyed for it (PTT gate player)": not play,
            "X's controller took no new 5066 traffic": not x_new_rx,
            "X's core does not hold it": not at_x,
        }
        return checks, {"sent": sent, "reason": reason, "keyed 5066": tx, "played": play, "X new arq rx": x_new_rx,
                        "X core rows": at_x, "link after": ev}

    def delivered_case(self, tag, settle=False, **more):
        text = f"JOINT WEB11 {tag} {self.nonce}"
        if settle:  # the other cases end quiet, and the ALE link's Twa does not wait
            self.quiet()
        before = self.keyed()
        sent = self.send(self.xaddr, text, **more)
        got = until(lambda: [m for m in self.at(self.x, text) if m.get("direction") == "in"], 60) or []
        self.quiet()
        tx, play = self.since(before)
        up, ev = self.link_state()
        row = sent.get("row") or {}
        sha = [q for q in self.arq(self.a).get("requests") or [] if q.get("state") == "delivered"]
        # X's core also keeps the raw frame as a capture row (from UNKNOWN); the message itself is the other row.
        message = [(m.get("body"), m.get("from"), m.get("to")) for m in got if m.get("state") == "received"]
        checks = {
            "X's core received the exact text": message == [(text, self.a.call, self.xaddr)],
            "it went on the 5066 link (frames keyed, no plain burst)": bool(tx) and not play,
            'sender shows "delivered"': row.get("state") == "delivered",
            "link to X up afterwards": up,
            "on the link first made": self.same_link(ev) == self.first_link,
        }
        return checks, {"sent": sent, "X core rows": got, "keyed 5066": len(tx), "played": play,
                        "node requests delivered": len(sha), "link after": ev}


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    for name in ("station", "link", "modem", "core", "bin", "web", "work"):
        ap.add_argument("--" + name, required=True)
    ap.add_argument("--nice", type=int, default=19)
    ap.add_argument("--port-offset", type=int, default=20000)
    ap.add_argument("--setup-only", action="store_true", help="stop after the link and the first message to X")
    args = ap.parse_args()
    for name in ("station", "link", "modem", "core", "bin", "web", "work"):
        setattr(args, name, os.path.abspath(getattr(args, name)))
    os.makedirs(args.work)
    tree = assemble(args)
    sys.dont_write_bytecode = True
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    sys.path.insert(0, str(tree / "tests"))
    import rt_stand
    move_ports(rt_stand, args.port_offset)
    limit_units(rt_stand, args.nice)
    map_other(rt_stand)

    for label, path in (("core", args.core), ("gale_rx.py", tree / "tools/gale_rx.py"),
                        ("arq_ctl.py", tree / "tools/arq_ctl.py"), ("s5066-node", os.path.join(args.bin, "s5066-node"))):
        print(f"sha256 {hashlib.sha256(pathlib.Path(path).read_bytes()).hexdigest()} {label}")
    stand = rt_stand.Stand(args.core, args.bin, args.web, root=os.path.join(args.work, "stand"))
    os.makedirs(stand.root, exist_ok=True)
    results, evidence, rc = {}, {}, 2
    try:
        stand.up()
        j = Joint(stand, rt_stand)
        evidence["book"] = j.book()
        evidence["ale answers on"] = j.answer_grant()
        call = j.call_x()
        evidence["ale call"] = call
        if not call.get("ok") or not until(
                lambda: any(e.get("to") == j.xaddr and e.get("arq") for e in j.a.ctl({"cmd": "status"}).get("linked") or []),
                90):
            raise rt_stand.StandError(f"no ALE link to {j.xaddr} with ARQ: {call}{j.a.logs()}{j.x.logs()}")
        # The first message to X makes the 5066 link; it is point 4 too.
        j.first_link = None
        results["4 first message to X"], evidence["4 first message to X"] = j.delivered_case("TO X FIRST", settle=True)
        # There was no link before this message, so it is the one the others are compared with.
        del results["4 first message to X"]["on the link first made"]
        up, ev = j.link_state()
        evidence["1 link"] = ev
        node = [p for p in subprocess.run(["ps", "-eo", "pid,ppid,args"], capture_output=True, text=True).stdout.splitlines()
                if os.path.join(args.bin, "s5066-node") in p]
        evidence["1 link"]["s5066-node processes"] = node
        results["1 5066 link to X up"] = {"controller status: link made to X, ARQ offered": up,
                                          "two real s5066-node processes run": len(node) == 2}
        j.first_link = j.same_link(ev)
        if not up:
            raise rt_stand.StandError(f"the 5066 link to X is not up: {ev}{j.a.logs()}")
        for name, case in () if args.setup_only else (("2 message to another station", lambda: j.refused_case(OTHER, "TO OTHER")),
                           ("3 message to ALL", lambda: j.refused_case("ALL", "TO ALL")),
                           ("4 message to X after the refusals", lambda: j.delivered_case("TO X AGAIN")),
                           ("extra: message to X with transport non-arq (the controller puts it on the link)",
                            lambda: j.delivered_case("TO X PROMOTED", transport="non-arq"))):
            results[name], evidence[name] = case()
        rc = 0 if all(all(c.values()) for c in results.values()) else 1
    except Exception:
        evidence["stopped"] = traceback.format_exc()
        print(evidence["stopped"])
    finally:
        stand.close()
        with open(os.path.join(args.work, "evidence.json"), "w", encoding="utf-8") as f:
            json.dump({"results": results, "evidence": evidence}, f, indent=1, default=str)
        for name, checks in results.items():
            print(f"{'PASS' if all(checks.values()) else 'FAIL'} {name}")
            for what, ok in checks.items():
                print(f"    {'ok ' if ok else 'NOT'} {what}")
        print(f"rc={rc} evidence {os.path.join(args.work, 'evidence.json')}")
    return rc


if __name__ == "__main__":
    sys.exit(main())
