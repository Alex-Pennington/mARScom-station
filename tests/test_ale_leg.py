#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""tools/ale_leg.py, T3's ALE leg as a walk (Alex, 2026-11-30: "The ALE leg is a walk"), against stub kiosks that
answer keys as gale-web's SETTINGS, STEPS, BOOK and the confirm panel do, and stub cores that answer only the reads
`steps` and `ale_calls`. No station.

  python3 -I tests/test_ale_leg.py
"""
import inspect
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "tools"))

import agent_walk as aw  # noqa: E402
import ale_leg  # noqa: E402
import arq_ctl  # noqa: E402
import gale_sheet  # noqa: E402

W = gale_sheet.words   # the stub kiosk draws the default profile's words from the sheet, with their tags
ALE_ROW_LABEL = W("step.label.ale_answer")   # the STEPS row's label, as the kiosk draws it
NO_REPLY_START = W("ale.no-reply-start")

DRAWS = "not applicable: draws-ssh-hold is not yes in gale-rx.conf: without the held-open connection the 857Draws unit cannot start an answer inside Twr"
NO_LINK = "not applicable: ale-link is not set in gale-rx.conf: this station makes no ALE link"
NO_GRANT = "no standing grant for ale in service svc: the operator turns ALE answers on with a y"
aw.ALE_LINE_S = aw.STEPS_ROWS_S = 0.3   # SETTINGS's ALE line and STEPS' rows, waited for this long here
aw.ALE_STEP_S = aw.ALE_CALL_S = 2       # each question and each call, here
aw.BOOK_READ_S = 0
aw.MAIN_LINK_S = aw.MAIN_END_S = 0.5   # MAIN's ALE link line, waited for this long here
aw.ARM_S = 0
ale_leg.ctl = lambda io, req: io.ctl_req(req)  # gale-rx's control socket: the stub station's (Station.ctl_req)
DROP_CLEARED = "PASS har: the message by ARQ: its test drop cleared (arq_test_drop: ok; status.arq.test_drop reads none)"
ADDR = {"gangleri": "TESTGA1", "har": "TESTHA1"}
CALL = {"gangleri": "TESTGC", "har": "TESTHC"}   # each station's call, the frame's name (made up)
# One AleAnswer row's fields (core-api.json AleAnswer; api_ale.cpp calls_reply), the timings a radio head gives.
ANSWER_ROW = {"from": "", "service": "svc", "channel": "", "result": "", "why": "", "at": "", "answer_tx_ms": 802.0,
              "answer_order_ms": 3.1, "answer_gate_ms": None, "answer_send_ms": 7.0, "answer_ptt_ms": 175.0,
              "answer_play_ms": None, "answer_sum_ms": 1050.1, "answer_rx_ms": 104.9}
# The operator kiosk's STEPS rows (gale-web core/steps.ts OPERATOR_STEPS): bench and the PTT line are the engineering
# kiosk's (Alex, 2026-12-04), not rows of the screen.
STEP_ROWS = ["dummy_load", "first_on_air", "ale_answer"]   # their data-id, the core's step
# A radio head's answer as its BOOK shows it (core/ale.ts answerTiming; docs/ale-link.md, "The answer's timing").
ANSWER = ("; the answer: ale-link's frame +802.0 ms, the order +3.1 ms, the DUMMY LOAD attestation read back +63.0 ms, "
          "draws-send started +7.0 ms, PTT on (the Pi's clock) +175.0 ms; 1050.1 ms from the call's decoded end to PTT on; "
          "the call's end decoded late by the receive path, at least 104.9 ms (the sender's clock); not counted: PTT on to the audio")
MEASURED_ANSWER = ["MEASURED har: BOOK: the answer, ale-link's frame: +802.0 ms from the call's decoded end",
                   "MEASURED har: BOOK: the answer, the order: +3.1 ms after the phase before",
                   "MEASURED har: BOOK: the answer, the DUMMY LOAD attestation read back: +63.0 ms after the phase before",
                   "MEASURED har: BOOK: the answer, draws-send started: +7.0 ms after the phase before",
                   "MEASURED har: BOOK: the answer, PTT on (the Pi's clock): +175.0 ms after the phase before",
                   "MEASURED har: BOOK: the answer in all: 1050.1 ms from the call's decoded end to PTT on",
                   "MEASURED har: BOOK: the call's end decoded late by the receive path: at least 104.9 ms (the sender's clock)",
                   "MEASURED har: BOOK: not measured: PTT on to the audio"]
QUESTION = "Answer ALE calls to this station's own address, under automatic control, until the run ends or it is turned off."


class Station:
    """One station: its kiosk (keys in, text out, as gale-web's frame, SETTINGS, STEPS, BOOK and the confirm panel
    answer them) and its core (the reads steps and ale_calls only). applies False: SETTINGS shows no ALE answers
    line, STEPS' ALE ANSWER row does not apply, and BOOK has no ALE link control. A call placed here links when the
    peer's ALE answers are on; else it fails with no response, and the peer's BOOK shows the call it did not answer."""

    def __init__(self, name, applies=True, on=False, why=None, steps_row=True):
        self.station, self.applies, self.on, self.why, self.steps_row = name, applies, on, why, steps_row
        self.screen, self.layer = "MAIN", "Operate"
        self.pressed, self.reqs, self.ops = [], [], []
        self.sel, self.q, self.said = None, None, ""
        self.peer = None
        self.mute = False   # its ALE answers read on, and it answers no call (the far end of a failed call)
        self.book = [("PEER STATION", ADDR["har" if name == "gangleri" else "gangleri"]), ("PRACTICE ALL", "")]
        self.calls, self.links, self.answers, self.seq = [], [], [], 0
        self.reply = 1043.5     # where the peer's reply started, as this station's controller measured it (None: none)
        self.early = 4.0        # the most it can read early (None: not bounded)
        self.api_reply = None   # what ale_calls reads, when it is not what the screen shows
        self.measured = ""      # its call line's measured late terms (core/ale.ts replyText), as shown
        self.answer_text = ANSWER  # the answer's timing its BOOK shows on a call it answered ("" none)
        self.ended = None       # the newest end MAIN shows: (peer, role words, why), or None
        self.main_shows = True  # MAIN draws its ALE link line (screens/main/link.ts); False: a MAIN that draws none
        self.api_channel = "N1"  # the channel ale_calls reads for a link or its end, when it is not what MAIN shows
        self.incoming = False   # its MAIN shows Incoming: a call to it heard on its scanner (frame/radio-state.ts)
        self.pick = None        # BOOK l's pick of channel while open: {"to", "rows", "sel"} (Book.tsx)
        self.channels = ["03DALE", "07DALE", "10DALE", "14BALE"]  # its service's channels, as channels_list gives them
        self.placed_on = []     # the channel each call placed here went on ('' : the radio's, as now)
        self.ctl = "fake-ctl"   # its station controller's status, read only (--scanning): ctl_doc
        self.ctl_doc = {}
        # The first link this station called ends on Twa before its r (ale-link: "no activity for Twa" here, and its
        # courtesy TWAS ends the far end, "terminated by peer (TWAS)"); "peer": the far end's Twa ends it instead.
        self.twa_first = None
        # status.arq of its station controller (tools/arq_ctl.py view), its node ready on the radio; 6c's fake runner
        # fills it as a run would. drop_ok False: arq_test_drop is refused; drop_sticks: an empty spec clears nothing.
        self.arq = {"running": True, "ready": True, "why": "", "air": {"kind": "radio", "ready": True},
                    "link": {"to": None, "role": None, "why": "no ALE link", "setup_ms": None, "called_setup": False},
                    "test_drop": {"setting": None, "spec": None, "dropped": []}, "requests": [], "tx": [], "rx": [],
                    "refused": [], "resent": [], "turnarounds": [], "ack_wait_ms": 9000}
        self.drop_ok, self.drop_sticks, self.drops_set, self.ctl_cmds = True, False, [], []

    def ctl_req(self, req):
        """gale-rx's control socket (ale_leg.ctl): status (ctl_doc and status.arq) and arq_test_drop, nothing else."""
        self.ctl_cmds.append(req["cmd"])
        if req["cmd"] == "status":  # as gale-rx answers it: the node's records only when asked (arq history)
            if req.get("arq") == "history":  # its own records, the very dict a run fills
                return dict(self.ctl_doc, arq=self.arq)
            return dict(self.ctl_doc, arq=dict({k: v for k, v in self.arq.items() if k not in arq_ctl.HISTORY},
                                               history=False))
        if req["cmd"] == "arq_test_drop":
            self.drops_set.append(req["spec"])
            if not self.drop_ok:
                return {"ok": False, "error": "arq_test_drop: refused"}
            if req["spec"] or not self.drop_sticks:
                self.arq["test_drop"]["setting"] = req["spec"] or None
            return {"ok": True}
        raise AssertionError(f"the leg asked the controller for {req['cmd']}")

    # the core: read only
    def api(self, req):
        self.reqs.append(req["cmd"])
        if req["cmd"] == "status":  # the core's status (core-api.json status reply): the frame's name is its station
            return {"ok": True, "store_mode": "sqlite", "station": CALL[self.station], "modem": "ms110", "modem_ready": True,
                    "modem_busy": False, "sending": "", "queued": 0, "emcon": False}
        if req["cmd"] == "steps":
            row = ({"ok": self.on, "applies": True, "why": "" if self.on else "not granted", "services": ["svc"],
                    "granted": ["svc"] if self.on else []} if self.applies else
                   {"ok": False, "applies": False, "why": self.why, "services": [], "granted": []})
            return {"ok": True, "steps": {"dummy_load": {"ok": True}, "ale_answer": row}}
        if req["cmd"] == "ale_calls":
            # api_ale.cpp calls_reply: ale; calls (AleCallState, newest first); linked; answers (AleAnswer, newest first)
            rep = self.api_reply if self.api_reply is not None else self.reply
            ch = self.api_channel
            calls = []
            for n, (p, to, st, w) in enumerate(self.calls):
                got = st in ("linked", "ended") and rep is not None
                calls.append({"claim": f"c{len(self.calls) - n}", "to": to, "service": "svc", "channel": ch, "placed": p,
                              "state": st, "why": w, "since": "2099-12-31T15:00:10Z" if st == "linked" else "",
                              "at": "2099-12-31T15:01:00Z" if st in ("ended", "failed") else "",
                              "reply_ms": rep if got else None, "twr_ms": 1306.7 if got else None,
                              "reply_early_ms": self.early if got else None,
                              "reply_unmeasured": ["rx_path"] if got else [], "reply_tx_start_ms": None,
                              "reply_rx_path_ms": None})
            answers = []
            if self.ended and self.ended[1] == "it called this station":
                answers.append(dict(ANSWER_ROW, **{"from": self.ended[0], "channel": ch, "result": "released",
                                                   "why": self.ended[2], "at": "2099-12-31T15:01:00Z"}))
            answers += [dict(ANSWER_ROW, **{"from": a, "channel": ch, "result": "linked", "why": "",
                                            "at": "2099-12-31T15:00:10Z"}) for a in self.links]
            return {"ok": True, "ale": {"radio": "ft897d", "running": True, "service": "svc", "why": ""},
                    "calls": calls,
                    "linked": ([{"to": to, "role": "caller", "service": "svc", "channel": ch, "since": "2099-12-31T15:00:10Z"}
                                for _, to, st, _ in self.calls if st == "linked"]
                               + [{"to": a, "role": "called", "service": "svc", "channel": ch, "since": "2099-12-31T15:00:10Z"}
                                  for a in self.links]),
                    "answers": answers}
        raise AssertionError(f"the walk asked the core for {req['cmd']}: an act goes through the kiosk's keys")

    # its station controller, read only (--scanning)
    def ctl_status(self):
        return self.ctl_doc

    # what the far end does
    def resolve(self):
        for i, (p, to, st, w) in enumerate(self.calls):
            if st == "calling":
                if self.peer.on and not self.peer.mute:
                    self.calls[i] = (p, to, "linked", "")
                    self.peer.links.append(ADDR[self.station])
                    self.peer.answers.append(W("ale.answer-linked", {"from": ADDR[self.station], "service": "svc",
                                                                     "tail": self.peer.answer_text}))
                else:
                    self.calls[i] = (p, to, "failed", "no response")
                    self.peer.answers.append(W("ale.answer-refused", {"from": ADDR[self.station], "why": NO_GRANT}))

    # the kiosk, drawn from the sheet with its tags (frame/parts.tsx, Settings.tsx, Steps.tsx, Book.tsx, link.ts)
    def rows(self):
        """The selectable rows of the screen: [(data-id, its line)]."""
        if self.screen == "STEPS":
            out = []
            for step in STEP_ROWS[:2] + (["ale_answer"] if self.steps_row else []):
                st = "step.state-done" if step != "ale_answer" else (
                    "step.not-here" if not self.applies else "step.state-granted" if self.on else "step.state-not-done")
                out.append((step, W(f"step.label.{step}"), st))
            return out
        if self.screen == "BOOK":
            return [(n, f"{n}\tstation\t{c or '-'}\t-\t-\tsvc", None) for n, c in self.book]
        return []

    def say(self, tag, slots=None):
        """The help line's note, drawn by t() (data-text-id its tag)."""
        self.said = (W(tag, slots), tag)

    def call_line(self, p, to, st, w):
        """core/ale.ts callLine, from the sheet."""
        head = W("ale.call-head-placed", {"to": to, "at": p})
        where = W("ale.call-where", {"channel": "N1", "service": "svc"})
        if st == "linked":
            early = (W("ale.early-by", {"ms": f"{self.early:.1f}"}) if self.early is not None else W("ale.early-unbounded"))
            reply = (W("ale.reply", {"ms": f"{self.reply:.1f}", "twr": W("ale.ms", {"ms": "1306.7"}), "early": early,
                                     "late": self.measured,
                                     "not": W("ale.not-counted", {"not": W("ale.term.rx_path") + ", " + W("ale.term.tx_start")})})
                     if self.reply is not None else NO_REPLY_START)
            return W("ale.call-linked", {"head": head, "where": where, "since": "", "reply": reply})
        if st == "calling":
            return W("ale.call-calling", {"head": head, "where": where})
        if st == "failed":
            return W("ale.call-failed", {"head": head, "why": w, "tail": ""})
        return W("ale.call-ended-why", {"head": head, "why": w, "tail": ""}) if w else W("ale.call-ended", {"head": head, "tail": ""})

    def text(self):
        self.resolve()
        lines, els = [], []
        if self.screen == "MAIN":
            peer = ADDR['har' if self.station == 'gangleri' else 'gangleri']
            word = "Incoming" if self.incoming else "Scanning"
            els.append({"tid": "state-word", "id": "state-word", "st": word,
                        "text": W("state-word", {"word": W(f"rstate.word.{word}").upper()})})
            if self.incoming:
                lines.append(f"Call from {peer} on N1 SINAD 21")
        if self.screen == "SETTINGS" and self.applies:
            tag = "settings-ale.on" if self.on else "settings-ale.off"
            lines.append(W("settings-ale.before") + W(tag) + W("settings-ale.after.off" if self.on else "settings-ale.after.on"))
            els += [{"tid": "settings-ale", "text": lines[-1]}, {"id": tag, "in": "settings-ale", "text": W(tag)}]
        rows = self.rows()
        sel_line = None
        for n, (rid, line, state) in enumerate(rows):
            row, sel = f"{'steps' if self.screen == 'STEPS' else 'book'}-row-{n}", self.sel == n
            if sel:
                sel_line = line
            if self.screen == "STEPS":
                lines.append(f"{line}\t{W(state)}")
                els += [{"tid": row, "row": row, "rid": rid, "sel": sel, "text": lines[-1]},
                        {"tid": "msg-list-cell", "id": f"step.label.{rid}", "in": row, "row": row, "rid": rid, "sel": sel, "text": line},
                        {"tid": "msg-list-cell", "id": state, "in": row, "row": row, "rid": rid, "sel": sel, "text": W(state)}]
            else:
                lines.append(line)
                els.append({"tid": row, "row": row, "rid": rid, "sel": sel, "text": line})
        if self.screen == "BOOK":
            tag, slots = ("book-ale-control", {"radio": "ft897d", "service": W("book-ale-control.service", {"service": "svc"})}) \
                if self.applies else ("book-ale-control.none", {"why": self.why})
            lines.append(W(tag, slots))
            els.append({"tid": "book-ale-control", "id": tag, "in": "book-ale", "text": lines[-1]})
            for c in self.calls:
                lines.append(self.call_line(*c))
                els.append({"tid": "book-ale-call", "in": "book-ale", "text": lines[-1]})
            for a in self.links:
                lines.append(W("book-ale-link", {"to": a, "role": W("book-ale-link.called"), "channel": "N1", "service": "svc", "since": ""}))
                els.append({"tid": "book-ale-link", "id": "book-ale-link", "in": "book-ale", "text": lines[-1]})
            for a in self.answers:
                lines.append(a)
                els.append({"tid": "book-ale-answer", "in": "book-ale", "text": a})
        if self.screen == "MAIN" and self.main_shows:
            for tid, x, tag in self.main_link():
                lines.append(x)
                els.append({"tid": tid, "id": tag, "in": "main-ale", "text": x})
        if self.pick:
            prow = [("", W("book-ale-pick.default"))] + [(c, c) for c in self.channels]
            els.append({"tid": "book-ale-pick-title", "id": "book-ale-pick-title", "in": "book-ale-pick", "text": W("book-ale-pick-title")})
            for n, (rid, x) in enumerate(prow):
                row = f"book-ale-pick-list-row-{n}"
                els.append({"tid": row, "row": row, "rid": rid, "sel": self.pick["sel"] == n, "text": x})
            lines += [W("book-ale-pick-title")] + [x for _, x in prow]
            return self.draw(lines + ["[selected]", "  " + prow[self.pick["sel"]][1]], els)
        if self.q:
            lines += [self.q["text"], "N No (default)", "y Yes: keyboard only"]
            els += [{"tid": "confirm-question", "id": self.q.get("id", ""), "in": "confirm", "text": self.q["text"]},
                    {"tid": "confirm-no", "in": "confirm", "text": "N No (default)"}]
        elif self.said:
            text, tag = self.said if isinstance(self.said, tuple) else (self.said, "")
            lines.append(text)
            els.append({"tid": "help-line", "id": tag, "text": text})
        if sel_line is not None:
            lines += ["[selected]", "  " + sel_line.replace("\t", " ")]
        return self.draw(lines, els)

    def draw(self, lines, els):
        layer = "layer.operate" if self.layer == "Operate" else "layer.station"
        return (f"{self.screen}\n{W(layer)}\n" + "".join(x + "\n" for x in lines)
                + aw.tags_text([{"tid": "screen-id", "text": self.screen}, {"tid": "layer", "id": layer, "text": W(layer)}] + els))

    def main_link(self):
        """MAIN's ALE link lines (screens/main/link.ts linkRows): each link up, else the newest end, else none:
        [(testid, words, data-text-id)]."""
        where = W("main-ale-where", {"channel": "N1", "service": "svc"})
        since = W("main-ale-up.since", {"time": "15:00:10Z"})
        up = ([("main-ale-up", W("main-ale-up", {"lead": W("main-ale-up.lead"), "peer": to, "role": W("main-ale-role.caller"),
                                                 "where": where, "since": since}), "main-ale-up")
               for _, to, st, _ in self.calls if st == "linked"]
              + [("main-ale-up", W("main-ale-up", {"lead": W("main-ale-up.lead"), "peer": a, "role": W("main-ale-role.called"),
                                                   "where": where, "since": since}), "main-ale-up") for a in self.links])
        if up:
            return up
        if self.ended:
            role = "main-ale-role.caller" if self.ended[1] == "this station called" else "main-ale-role.called"
            return [("main-ale-end", W("main-ale-end", {"lead": W("main-ale-end.lead-ended"), "peer": self.ended[0],
                                                        "role": W(role), "where": where,
                                                        "at": W("main-ale-end.at", {"time": "15:01:00Z"}),
                                                        "why": W("main-ale-why", {"why": self.ended[2]})}), "main-ale-end")]
        return [("main-ale-none", W("main-ale-none.lead"), "main-ale-none.lead")]

    def do(self, req):
        self.ops.append(req["op"])
        if req["op"] in ("peek", "text"):
            return {"text": self.text()}
        assert req["op"] == "keys", req
        k = req["keys"][0]
        self.pressed.append(k)
        if self.q:
            return self.answer(k)
        if self.pick:
            n = len(self.channels) + 1
            if k == "Home":
                self.pick["sel"] = 0
            elif k == "ArrowDown":
                self.pick["sel"] = min(self.pick["sel"] + 1, n - 1)
            elif k == "Enter":
                to, ch = self.pick["to"], ([""] + self.channels)[self.pick["sel"]]
                self.pick = None
                self.q = {"text": W("book-ale-call.ask", {"to": to}), "id": "book-ale-call.ask", "act": lambda: self.place(to, ch)}
            elif k == "Escape":
                self.pick = None
            else:
                raise AssertionError(f"the walk pressed {k} on the pick")
            return {}
        rows = self.rows()
        if k == "F8":
            self.layer = "Station setup" if self.layer == "Operate" else "Operate"
        elif k == "F10":
            self.screen, self.sel = "MAIN", None
        elif k == "x" and self.screen == "MAIN" and self.layer == "Station setup":
            self.screen = "SETTINGS"
        elif k in ("p", "b") and self.screen == "SETTINGS":
            self.screen, self.sel = {"p": "STEPS", "b": "BOOK"}[k], None
        elif k == "Home" and rows:
            self.sel = 0
        elif k == "ArrowDown" and rows:
            self.sel = 0 if self.sel is None else min(self.sel + 1, len(rows) - 1)
        elif k == "Enter" and self.screen == "STEPS" and self.sel is not None and rows[self.sel][0] == "ale_answer":
            self.q = {"text": QUESTION, "typed": "", "need": "ALE ANSWER", "act": self.grant}
        elif k == "l" and self.screen == "BOOK" and self.sel is not None:
            to = self.book[self.sel][1]
            if not to:
                self.say("book-ale-call.refused-why", {"why": "PRACTICE ALL is a collective, so a call to it is a group call"})
            else:
                self.pick = {"to": to, "sel": 0}  # BOOK picks the channel: the pick first
        elif k == "r" and self.screen == "BOOK":
            if self.twa_first and any(c[2] == "linked" for c in self.calls):
                self.twa_end(self.twa_first)
                self.twa_first = None
            up = [c for c in self.calls if c[2] == "linked"]
            if not up:
                self.say("book-say.no-call")
            else:
                self.q = {"text": W("book-ale-end.ask", {"to": up[0][1]}), "id": "book-ale-end.ask", "act": lambda: self.end(up[0][1])}
        else:
            raise AssertionError(f"the walk pressed {k} on {self.screen}")
        return {}

    def answer(self, k):
        q = self.q
        if k.startswith("text:") and "need" in q:
            q["typed"] += k[5:]
        elif k == "Enter" and "need" in q:
            q["done"] = q["typed"] == q["need"]
        elif k == "y" and ("need" not in q or q.get("done")):
            self.q = None
            q["act"]()
        else:  # every other key answers No
            self.q = None
            self.said = "not done"
        return {}

    def grant(self):
        self.on = True
        self.say("step.done", {"name": ALE_ROW_LABEL})

    def place(self, to, channel=""):
        self.placed_on.append(channel)
        self.seq += 1
        self.calls.insert(0, (f"15:00:{self.seq:02d}Z", to, "calling", ""))
        self.say("ale.placed-calling", {"to": to, "channel": "N1", "service": "svc"})

    def end(self, to, why="released", peer_why="terminated by peer (TWAS)"):
        self.calls = [(p, t, "ended" if t == to and s == "linked" else s, why if t == to and s == "linked" else w)
                      for p, t, s, w in self.calls]
        self.peer.links = [a for a in self.peer.links if a != ADDR[self.station]]
        self.ended = (to, "this station called", why)
        self.peer.ended = (ADDR[self.station], "it called this station", peer_why)
        self.say("book-ale-end.ended", {"to": to})
        for st in (self, self.peer):  # each controller stamps its link's end (status.arq.ale_ends, issue #95)
            st.arq.setdefault("ale_ends", []).append({"at": ale_leg.utc(ale_leg.now()), "to": to})

    def twa_end(self, whose):
        """The link ends on Twa (src/ale_link.h): at this end ("self"), or at the far end, whose TWAS ends it here."""
        to = next(t for _, t, s, _ in self.calls if s == "linked")
        if whose == "self":
            self.end(to, "no activity for Twa", "terminated by peer (TWAS)")
        else:
            self.end(to, "terminated by peer (TWAS)", "no activity for Twa")
        self.said = ""


def types_ns(**k):
    return type("NS", (), k)()


def kiosk(io, fn):
    """on_kiosk's stand-in: fn(driver) on the station's stub kiosk."""
    return fn(io)


def pair(**b):
    a, h = Station("gangleri", on=True), Station("har", **b)
    a.peer, h.peer = h, a
    return a, h


ROUNDTRIP_TS = os.path.join(os.path.dirname(HERE), "apps", "gale-web", "e2e-roundtrip", "roundtrip.ts")
SPEC_TS = os.path.join(os.path.dirname(HERE), "apps", "gale-web", "e2e-roundtrip", "roundtrip.spec.ts")


def roundtrip_steps(name="STEPS"):
    """roundtrip.ts STEPS (or ARQ_STEPS), read from its source: the names the round trip's result carries."""
    with open(ROUNDTRIP_TS, encoding="utf-8") as fh:
        body = re.search(rf"export const {name} = \[(.*?)\] as const;", fh.read(), re.S).group(1)
    return [m.group(2).replace("\\'", "'") for m in re.finditer(r"""(['"])((?:\\.|(?!\1).)*)\1""", body)]


def roundtrip_result(a, b, fail_at=None):
    """A RoundTripResult as roundtrip.ts writes it (save(): ok, a, b, adapters, id, steps, calls), A to B on the relays:
    every step ok, or the run stopped at fail_at with its error and captures."""
    steps = []
    for name in roundtrip_steps():
        if name == fail_at:
            steps.append({"name": name, "ok": False, "ms": 60012, "error": f"{CALL[b]}: the core has {CALL[a]}-7 in: not "
                          "within 60000 ms", "captures": ["/x/04-failed/A-relay.txt", "/x/04-failed/B-relay.txt"]})
            break
        note = {"each station in the other's book": "skipped: the stations keep their own books",
                "A sends to B": f"sent from MSG-COMPOSE as {CALL[a]}-7", "B's inbox shows it": "data-state new"}.get(name)
        steps.append(dict({"name": name, "ok": True, "ms": 1500}, **({"note": note} if note else {})))
    return {"ok": fail_at is None, "a": CALL[a], "b": CALL[b], "adapters": {"a": "relay", "b": "relay"},
            "id": f"{CALL[a]}-7", "steps": steps, "calls": []}


KEEP_T0 = 1_000_000.0  # Clock's start: the link up, as BOOK showed it


def keep_result(a, b, n=13, fail_at=None):
    """6b's result as roundtrip.ts keepLink writes it: A's message k and B's receipt of it, steps in that order, then
    the step that every frame went out; frames at each station as its core reported them, A's message k out at
    KEEP_T0 + 10k - 4 s, in at B 1 s later, B's receipt out at 10k + 1 s and in at A 1 s later. fail_at: the step
    name that failed (the sending stops there)."""
    steps, frames = [], []
    for k in range(1, n + 1):
        for name, note in ((f"A sends message {k} to B", f"sent from MSG-COMPOSE as {CALL[a]}-{k}"),
                           (f"B receipts message {k}", f"{CALL[a]}-{k} in; its receipt queued from MSG-VIEW (K, y) as "
                                                       f"{CALL[b]}-{k}")):
            if name == fail_at:
                steps.append({"name": name, "ok": False, "ms": 60012,
                              "error": f"{CALL[b]}: the core has {CALL[a]}-{k} in: not within 60000 ms"})
                if name.startswith("B receipts"):
                    continue  # a message lost on the air: B goes on to the next (keepLink)
                return {"ok": False, "a": CALL[a], "b": CALL[b], "adapters": {"a": "relay", "b": "relay"},
                        "id": f"{CALL[a]}-1", "steps": steps, "calls": [], "frames": frames}
            steps.append({"name": name, "ok": True, "ms": 1500, "note": note})
        t = KEEP_T0 + 10 * k
        frames += [{"station": "A", "own": True, "what": f"message {k} went out", "at_ms": (t - 4) * 1000},
                   {"station": "B", "own": False, "what": f"message {k} came in", "at_ms": (t - 3) * 1000},
                   {"station": "B", "own": True, "what": f"the receipt for message {k} went out", "at_ms": (t + 1) * 1000},
                   {"station": "A", "own": False, "what": f"the receipt for message {k} came in", "at_ms": (t + 2) * 1000}]
    steps.append({"name": "every message of A's and every receipt of B's went out", "ok": True, "ms": 900,
                  "note": f"{n} messages and {n} receipts"})
    return {"ok": not any(not x["ok"] for x in steps), "a": CALL[a], "b": CALL[b],
            "adapters": {"a": "relay", "b": "relay"}, "id": f"{CALL[a]}-1", "steps": steps, "calls": [], "frames": frames}


class Clock:
    """ale_leg.now's stand-in: 6b's runner moves it on by its rounds' time (LEG_KEEP_S and a little)."""

    def __init__(self):
        self.t = KEEP_T0

    def __call__(self):
        return self.t


class FakeTraffic:
    """LinkSend's stand-in: the round trip's result as roundtrip.ts writes it. It checks that no kiosk is walked
    between the go and the result (the test holds both relays then). clock: 6b's runner (keep_result), which moves
    the clock on by its rounds' time."""

    def __init__(self, stations, sender="gangleri", receiver="har", result="ok", code=0, prepare_why=None, clock=None,
                 lasted=None):
        self.stations, self.code, self.prepare_why, self.clock = stations, code, prepare_why, clock
        made = keep_result if clock is not None else roundtrip_result
        self.res = (made(sender, receiver) if result == "ok" else
                    None if result is None else made(sender, receiver, fail_at=result))
        self.lasted = ale_leg.LEG_KEEP_S + 5 if lasted is None else lasted
        self.events, self.held = [], None
        self.last = (None, None, "/x/playwright-leg-send.log")

    def prepare(self):
        self.events.append("prepare")
        return self.prepare_why

    def start(self):
        self.events.append("start")

    def go(self):
        self.events.append("go")
        self.held = [len(s.ops) for s in self.stations]

    def stop(self):
        self.events.append("stop")

    def wait_done(self, cap_s):
        """6b's runner: its traffic over and the kiosks let go; its rounds' time passes on the clock. Each station's
        status.arq gets the air of those rounds (issue #92): the caller keys each 10 s from 6 s in (2 s each), the
        called station 4 s after it, and each hears the other's burst (carrier to hand-over)."""
        self.events.append("done")
        assert [len(s.ops) for s in self.stations] == self.held, "a kiosk was walked while the test held its relay"
        self.held = None
        t0 = self.clock.t
        a, b = self.stations[0].arq, self.stations[1].arq
        for k in range(int(self.lasted // 10)):
            for st, other, off in ((a, b, 6), (b, a, 10)):
                on = t0 + 10 * k + off
                st["tx"].append({"at": ale_leg.utc(on - 1), "result": "sent", "frames": data(k),
                                 "done_at": ale_leg.utc(on + 2), "air_s": 2.0})
                other.setdefault("bursts", []).append({"carrier_at": ale_leg.utc(on), "at": ale_leg.utc(on + 2.5)})
        self.clock.t += self.lasted
        return True

    def end(self):
        self.events.append("end")

    def result(self, cap_s=ale_leg.LEG_SEND_CAP_S):
        self.events.append("result")
        if self.held is not None:
            assert [len(s.ops) for s in self.stations] == self.held, "a kiosk was walked while the test held its relay"
        self.last = (self.res, self.code, "/x/playwright-leg-send.log")
        return self.last

    def close(self):
        self.events.append("close")


def T(sec):
    """A status.arq stamp (arq_ctl now_text), sec seconds into the minute."""
    return f"2099-12-31T15:00:{sec:06.3f}Z"


def data(*fsns):
    return [{"type": "DATA-ONLY", "fsn": f, "kind": "operator data"} for f in fsns]


class FakeArq(FakeTraffic):
    """6c's runner (roundtrip.spec.ts, "ALE leg: a message by ARQ on the link"): ARQ_STEPS' result, and on its result
    both controllers' status.arq as the run left them: the sender's 4 data frames, the 3rd (sequence 2) dropped at the
    receiver once while its drop is set, resent and taken on the second try; the message and the receipt each
    confirmed. how: "ok", or a way it goes wrong: "no-drop" (nothing dropped, nothing resent), "no-resend" (dropped,
    never resent nor taken), "short" (2 data frames), "unconfirmed" (the sender's request not delivered)."""

    def __init__(self, stations, sender="gangleri", receiver="har", result="ok", code=0, how="ok", **k):
        super().__init__(stations, sender=sender, receiver=receiver, result=None, code=code, **k)
        self.sender, self.receiver, self.how = sender, receiver, how
        self.lead = {st: LEAD_SET[st] + 2.0 for st in LEAD_SET}  # each station's PTT lead on its keys, in ms
        names = roundtrip_steps("ARQ_STEPS")
        steps = []
        for n in names:
            if n == result:
                steps.append({"name": n, "ok": False, "ms": 60012, "error": f"{CALL[sender]}: MSG-VIEW's EVENTS on "
                              f"{CALL[sender]}-9 shows \"5066 ARQ confirmed the link transfer\": observation timeout after 60000 ms "
                              "(runner policy, not protocol); last request state: sent"})
                break
            steps.append({"name": n, "ok": True, "ms": 2000})
        self.res = {"ok": result == "ok", "a": CALL[sender], "b": CALL[receiver], "adapters": {"a": "relay", "b": "relay"},
                    "id": f"{CALL[sender]}-9", "steps": steps, "calls": []}

    def result(self, cap_s=ale_leg.LEG_SEND_CAP_S):
        """status.arq's stamps on the leg's clock, from its time now (the link up) on; the clock moves on 60 s."""
        st = {s.station: s for s in self.stations}
        a, b = st[self.sender].arq, st[self.receiver].arq
        clk = ale_leg.now
        base = clk()
        if isinstance(clk, Clock):
            clk.t += 60

        def T(sec):  # noqa: N802 - the module's T, on the leg's clock
            return ale_leg.utc(base + sec)
        dropping = b["test_drop"]["setting"] == "data3"
        a0, b0 = len(a["tx"]), len(b["tx"])  # its own keys follow: only these carry a PTT lead
        frames = data(0, 1) if self.how == "short" else data(0, 1, 2, 3)
        a["link"].update(to=ADDR[self.receiver], role="caller", why="", setup_ms=14800)
        a["tx"] += [{"at": T(30), "result": "sent", "frames": [{"type": "PHYSICAL LINK REQUEST", "fsn": None, "kind": "cas"}]},
                    {"at": T(36), "result": "sent", "frames": frames}]
        a["requests"].append({"kind": "operator", "bytes": 620, "submitted_at": T(29),
                              "state": "not delivered" if self.how == "unconfirmed" else "delivered", "seconds": 31.5})
        a["turnarounds"] += [{"at": T(40), "ms": 4210, "basis": "carrier", "key_end_at": T(35)},
                             {"at": T(56), "ms": 3900, "basis": "carrier", "key_end_at": T(51)}]
        b["tx"] += [{"at": T(33), "result": "sent", "frames": [{"type": "PHYSICAL LINK ACCEPTED", "fsn": None, "kind": "cas"}]},
                    {"at": T(48), "result": "sent", "frames": [{"type": "ACK-ONLY", "fsn": None, "kind": "ack"}]},
                    {"at": T(58), "result": "refused", "frames": data(0)}]
        b["rx"] += [{"at": T(47), "type": "DATA-ONLY", "fsn": f["fsn"], "result": "to the node"} for f in frames]
        b["requests"].append({"kind": "operator", "bytes": 80, "submitted_at": T(57), "state": "delivered", "seconds": 9.2})
        b["turnarounds"].append({"at": T(50), "ms": 3700, "basis": "carrier", "key_end_at": T(45)})
        if dropping and self.how != "no-drop" and self.how != "short":
            b["test_drop"]["dropped"].append({"at": T(47), "type": "DATA-ONLY", "fsn": 2})
            b["rx"] = [dict(e, result=ale_leg.ARQ_DROP_WHY) if e["fsn"] == 2 else e for e in b["rx"]]
            if self.how != "no-resend":
                a["tx"].append({"at": T(52), "result": "sent", "frames": data(2)})
                a["resent"].append({"fsn": 2, "first_at": T(36), "again_at": T(52), "wait_s": 16.2,
                                    "after_key_end_s": 5.9, "kind": "operator data"})
                b["rx"].append({"at": T(54), "type": "DATA-ONLY", "fsn": 2, "result": "to the node"})
        # each keyed transmission's PTT lead, as the controllers put it on status.arq.tx (docs/test-procedure.md,
        # "The PTT lead"): gale-key's 50 ms on gangleri, the Pi's 100 ms on har, each a few ms long
        for st, e in [(self.sender, e) for e in a["tx"][a0:]] + [(self.receiver, e) for e in b["tx"][b0:]]:
            if e["result"] == "sent":
                on = (ale_leg.epoch(e["at"]) or base) + 0.3
                e.update(ptt_on=ale_leg.utc(on), audio_start=ale_leg.utc(on + self.lead[st] / 1000),
                         lead_ms=self.lead[st], lead_set_ms=LEAD_SET[st], start_up_ms=None, lead_stamp="ptt_up")
        return super().result(cap_s)


LEAD_SET = {"gangleri": 50, "har": 100}  # each station's PTT lead setting: gale-key's PTT_SETTLE_S, the Pi's PTT_LEAD_MS


def lead_lines(caller="gangleri", called="har", n=None):
    """8e's lines when both leads are within the tolerance (FakeArq's leads), the caller first."""
    n = n or {caller: 3, called: 2}
    return [ln for st in (caller, called) for ln in (
        f"MEASURED {st}: the PTT lead, PTT on to the audio's start: {n[st]} keys ({n[st]} ARQ, 0 ALE), least "
        f"{LEAD_SET[st] + 2.0} ms, median {LEAD_SET[st] + 2.0} ms, most {LEAD_SET[st] + 2.0} ms, set to {LEAD_SET[st]} ms",
        f"PASS {st}: the PTT lead: median {LEAD_SET[st] + 2.0} ms, +2.0 ms off its setting {LEAD_SET[st]} ms, within 8 ms "
        f"(one 141B tone period)")]


def with_clock(clock, fn):
    saved = ale_leg.now
    ale_leg.now = clock
    try:
        return fn()
    finally:
        ale_leg.now = saved


LEADS = []  # 8e's lines (the PTT lead) of the last run or run_scan: split from the rest (split_leads)


def split_leads(lines):
    """The leg's lines less 8e's, which come last and are kept in LEADS for the tests that read them."""
    LEADS[:] = [x for x in lines if ": the PTT lead" in x]
    return [x for x in lines if ": the PTT lead" not in x]


def run(caller, called, traffic=None, keep=None, arq=None):
    lines = []
    traffic = traffic or FakeTraffic([caller, called])
    clock = keep.clock if keep is not None else Clock()
    ale_leg.REFUSED_AFTER_R.clear()
    keep = keep or FakeTraffic([caller, called], clock=clock)
    arq = arq or FakeArq([caller, called])
    rc = with_clock(clock, lambda: ale_leg.leg("gangleri", "har", {"gangleri": caller, "har": called}, ADDR,
                                               on_kiosk=kiosk, out=lines.append, traffic=traffic, keep=keep, arq=arq))
    return rc, split_leads(lines)


# 6c's lines when it passes (FakeArq "ok"), the caller gangleri and the called station har, between 6b's MAIN end and
# the end key's call: regexes, in order; MAIN's end follows.
def arq_lines(caller="gangleri", called="har"):
    to = ADDR[called]
    steps = [rf"^PASS {called if n.startswith('B') else caller}: the message by ARQ: {re.escape(n)}$"
             for n in roundtrip_steps("ARQ_STEPS")]
    return ([rf"^PASS {caller}: the message by ARQ: nothing refused after the r before it, up to this call$",
             rf"^PASS {called}: the message by ARQ: nothing refused after the r before it, up to this call$",
             rf"^PASS {called}: the message by ARQ: both stations run their 5066 node on the radio: {caller}: node ready, "
             rf"air radio ready; {called}: node ready, air radio ready$",
             rf"^PASS {called}: the message by ARQ: its test drop set to data3 \(arq_test_drop: ok; status\.arq\.test_drop "
             r"reads data3\)$",
             rf"^PASS {caller}: the message by ARQ: the call: BOOK: ALE call to {to} \(placed 15:00:03Z\): linked "]
            + steps +
            [rf"^MEASURED {caller}: the message by ARQ and its receipt took {2 * len(steps)} s of steps",
             rf"^PASS {caller}: the message by ARQ: ended with r: BOOK: ALE link to {to}: ended \(pressed F8 F10 x b r y "
             r"F10 F8\), \d+ s after BOOK showed the link$",
             rf"^PASS {caller}: the message by ARQ: 4 data frames keyed \(at least 3\)$",
             rf"^PASS {called}: the message by ARQ: the test drop took 1 data frame\(s\), sequence 2 \(it must take one, "
             r"the message's 3rd, sequence 2\)$",
             rf"^PASS {caller}: the message by ARQ: its node resent the dropped frame \(sequence 2, 16\.2 s after the first\)$",
             rf"^PASS {called}: the message by ARQ: the dropped frame taken on the second try \(heard: \['dropped: the test "
             r"drop \(arq-test-drop\)', 'to the node'\]\)$",
             rf"^PASS {called}: the message by ARQ: every data frame reached its node \(sent \[0, 1, 2, 3\], taken in the "
             r"order \[0, 1, 3, 2\]\)$",
             rf"^PASS {caller}: the message by ARQ: its node confirmed the transfer to the next hop \(the far station's receipt proves delivery\): "
             r"delivered$",
             rf"^PASS {called}: the message by ARQ: the receipt went back by ARQ and was confirmed delivered: delivered$",
             rf"^PASS {caller}: the message by ARQ: every turnaround on this link inside the ACK wait \(9000 ms\): 2 "
             r"measured$",
             rf"^PASS {called}: the message by ARQ: every turnaround on this link inside the ACK wait \(9000 ms\): 1 "
             r"measured$",
             # FakeArq keys no FRC or FRA and its far node is handed no CAS-1 burst: the set-up is not broken down
             # (CasBreakdown tests it from a choice 6 run's records)
             rf"^MEASURED {caller}: CAS-1 set-up \(PHYSICAL LINK REQUEST to its FULL RESET ACK\): 14800 ms; not broken "
             rf"down: {called}'s node was handed no PHYSICAL LINK REQUEST after {caller} keyed it$",
             rf"^MEASURED {caller}: turnarounds, its key's end to the far burst's carrier: 2, least 3900 ms, median 4210 "
             r"ms, most 4210 ms, against the ACK wait 9000 ms \(4790 ms to spare at the most\)$",
             rf"^MEASURED {called}: turnarounds, its key's end to the far burst's carrier: 1, least 3700 ms, median 3700 "
             r"ms, most 3700 ms, against the ACK wait 9000 ms \(5300 ms to spare at the most\)$",
             rf"^MEASURED {caller}: resends: 1, the first 16\.2 s after the frame was first handed to the air, 5\.9 s "
             r"after that key's end$",
             rf"^MEASURED {caller}: confirm latency, submitted to the node's confirm: 31\.5 s \(620 bytes\)$",
             rf"^MEASURED {caller}: keys used for ARQ on this link, from its up to r: 3 transmissions keyed of 3 from "
             r"its node$",
             rf"^MEASURED {called}: confirm latency, submitted to the node's confirm: 9\.2 s \(80 bytes\)$",
             rf"^MEASURED {called}: keys used for ARQ on this link, from its up to r: 2 transmissions keyed of 3 from "
             r"its node, 1 not keyed$"])


def keep_lines(caller, called, n=13):
    """6b's lines for a link that outlived the old bound (keep_result, Clock), between the first link's MAIN end and
    the end key's call: the call, the read, r, then the traffic and the gaps at each station up to r. MAIN's
    end follows."""
    to = ADDR[called]
    return [rf"^PASS {caller}: the link past the old bound: the call: BOOK: ALE call to {to} \(placed 15:00:02Z\): linked ",
            rf"^PASS {caller}: the link outlived the old bound \(120 s\) while traffic flowed: ale_calls reads it linked "
            r"135 s after BOOK showed it$",
            rf"^PASS {caller}: the link past the old bound: ended with r: BOOK: ALE link to {to}: ended \(pressed F8 F10 "
            r"x b r y F10 F8\), 135 s after BOOK showed the link$",
            rf"^PASS {caller}: on the link past the old bound: {n} messages sent, each once the receipt for the one "
            rf"before was in, and {n} receipted by {called}; every step passed$",
            rf"^MEASURED {caller}: the messages and their receipts on the link past the old bound took \d+ s of steps, "
            r"ending 135 s after BOOK showed the link$",
            ] + [x for st, first, core, what in ((caller, "its own key", 6, "message 1 went out"),
                                                 (called, "a burst heard", 7, "message 1 came in")) for x in (
                rf"^MEASURED {st}: on the link past the old bound, the longest time with nothing on the air at {st} was "
                rf"6\.0 s \(Twa 30 s\), between the link up and {first}; 13 of its own keys and 13 bursts heard, from "
                r"its controller's status\.arq, from the link up to r$",
                rf"^PASS {st}: on the link past the old bound, the air never went quiet for Twa while the link held "
                r"\(6\.0 s at most, Twa 30 s\)$",
                rf"^MEASURED {st}: the core's message states on that link \(each core read each second; a message with "
                rf"ARQ reads sent when its node confirms delivery, so not air time\): the longest between them {core} s, "
                rf"between the link up and {what}; {n} of its own and {n} received$")]


READ_KEYS = ["F8", "F10", "x", "F10", "F8"]
# MAIN's ALE link line on both kiosks (screens/main/link.ts; docs/ale-link.md, "MAIN's link line"), up and then ended.
MAIN_UP = ["PASS gangleri: MAIN: ALE link up: TESTHA1 (this station called) on N1 (svc) since 15:00:10Z; ale_calls confirms it (pressed nothing)",
           "PASS har: MAIN: ALE link up: TESTGA1 (it called this station) on N1 (svc) since 15:00:10Z; ale_calls confirms it (pressed nothing)"]
MAIN_ENDED = ["PASS gangleri: MAIN: ALE link ended: TESTHA1 (this station called) on N1 (svc) at 15:01:00Z: released; ale_calls confirms it (pressed nothing)",
              "PASS har: MAIN: ALE link ended: TESTGA1 (it called this station) on N1 (svc) at 15:01:00Z: terminated by peer (TWAS); ale_calls confirms it (pressed nothing)"]


def traffic_lines(sender, receiver):
    """The leg's PASS lines for a round trip on the link that passed (roundtrip_result), A the sender."""
    out = []
    for x in roundtrip_result(sender, receiver)["steps"]:
        who = receiver if x["name"].startswith("B") else sender
        out.append(f"PASS {who}: on the link: {x['name']}{': ' + x['note'] if x.get('note') else ''}")
    return out


def at(lines, rx):
    """The index of the first line matching rx."""
    return next(i for i, x in enumerate(lines) if re.search(rx, x))


class Scanning(unittest.TestCase):
    """--scanning (Alex, 2026-12-01: Har calls, Gangleri scans on its RSP2): the caller picks a channel in the called
    station's scan plan that is not its park ("BOOK picks the channel"); once linked the message goes on the link; the
    end key's call tests the end key; after it the called station's MAIN shows Incoming (it holds 60 s, so first) and its
    controller's status.scan_cue shows the cue followed on that channel, with the MEASURED lines."""

    # status.scan_cue.last as gale_rx.py cue_note writes it, newest first: channel, service, result, why, at, and the
    # cue's times to the ms.
    CUE = [{"channel": "03DALE", "service": "svc", "result": "ended", "why": "the link ended", "at": "2026-12-01T15:00:20Z",
            "heard_at": "2026-12-01T15:00:02.000Z", "followed_at": "2026-12-01T15:00:02.350Z",
            "tuned_at": "2026-12-01T15:00:02.600Z"},
           {"channel": "03DALE", "service": "svc", "result": "followed", "why": "", "at": "2026-12-01T15:00:02Z",
            "heard_at": "2026-12-01T15:00:02.000Z", "followed_at": "2026-12-01T15:00:02.350Z"}]

    # The real shapes, read from Gangleri's station controller (status, scan_status) on 2026-12-01, read only, the
    # values made up: scan_status's receivers[0] and its scanner fields as ale-scan's status_json gives them
    # (channel_labels: the window it is on now; trim_channels: every automatic-control channel of the plan;
    # service_channels and service_auto_channels: counts), and status.radios' rows.
    SCAN_STATUS = {"ok": True, "receivers": [{
        "radio": "rsp2", "driver": "ale-scan", "reachable": True, "why": "", "polled_at": "2026-12-01T15:00:00Z",
        "last_ok_at": "2026-12-01T15:00:00Z", "services": ["svc"],
        "scanner": {"state": "scan", "plan": "scan-0123456789ab.plan", "window": 4, "channel_labels": ["28BALE"],
                    "channel_services": ["svc"], "trim_available": True, "trim_active": False,
                    "trim_channels": ["03DALE", "07DALE", "10DALE", "14BALE"],
                    "service_channels": {"svc": 9}, "service_auto_channels": {"svc": 4}}}]}
    RADIOS = [{"radio": "ft897d", "transmit": True, "radioChannel": "14BALE", "service": "svc", "since": "2026-12-01T15:00:00Z",
               "source": "park", "radioMode": "DIG", "radioKeyed": False, "claim": None,
               "schedule": {"service": "svc", "deferred": False, "why": ""}},
              {"radio": "rsp2", "transmit": False, "radioChannel": None, "service": None, "since": None, "source": None,
               "radioMode": None, "radioKeyed": False, "claim": None, "schedule": {"service": None, "deferred": False, "why": ""}}]

    @staticmethod
    def ale_last(role, to, channel, result, why="", **more):
        """One status.ale.last outcome as ale_ctl.py note writes it (newest first)."""
        return dict({"claim": "k1", "to": to, "service": "svc", "channel": channel, "role": role, "result": result,
                     "why": why, "at": "2026-12-01T15:00:20Z"}, **more)

    def setUp(self):
        self.saved = aw.line_call
        self.scan_status = json.loads(json.dumps(self.SCAN_STATUS))
        aw.line_call = lambda addr, req, timeout=20: self.scan_status

    def tearDown(self):
        aw.line_call = self.saved

    @staticmethod
    def levels(frm, overs):
        """status.ale.rx_level (tools/ale_ctl.py): frames from frm, each over the floor by one of overs, newest first."""
        t = time.time()
        return [{"from": frm, "over_db": o, "level_db": 45.5 + o, "floor_db": 45.5, "busy_db": 4.0, "blocks": 38,
                 "at": t + i} for i, o in enumerate(overs)][::-1]

    def stations(self, cue=True, incoming=True, at_g=(8.5, 9.1), at_h=(11.0,)):
        g, h = pair(on=True)
        g.on, g.incoming = False, incoming
        g.ctl_doc = {"radios": json.loads(json.dumps(self.RADIOS)),
                     "scan_cue": {"active": None, "last": self.CUE if cue else []},
                     "ale": {"radio": "ft897d", "running": True, "service": "svc", "why": "",
                             "last": [self.ale_last("called", None, "03DALE" if cue else "14BALE", "released",
                                                    "terminated by peer (TWAS)")],
                             **({"rx_level": self.levels(ADDR["har"], at_g)} if at_g is not None else {})}}
        h.ctl_doc = {"ale": {"radio": "ft857d", "running": True, "service": "svc", "why": "",
                             **({"rx_level": self.levels(ADDR["gangleri"], at_h)} if at_h is not None else {}),
                             "last": [self.ale_last("caller", ADDR["gangleri"], "03DALE", "released", "released",
                                                    reply_ms=1043.5, twr_ms=1306.7, reply_early_ms=4.0,
                                                    reply_unmeasured=["rx_path"], reply_tx_start_ms=None,
                                                    reply_rx_path_ms=None, scan_call_ms=7056.0)]}}
        return g, h

    def run_scan(self, gangleri, har, traffic=None):
        lines = []
        self.traffic = traffic or FakeTraffic([gangleri, har], sender="har", receiver="gangleri")
        clock = Clock()
        self.keep = FakeTraffic([gangleri, har], sender="har", receiver="gangleri", clock=clock)
        self.arq = FakeArq([gangleri, har], sender="har", receiver="gangleri")
        rc = with_clock(clock, lambda: ale_leg.leg("har", "gangleri", {"gangleri": gangleri, "har": har}, ADDR,
                                                   on_kiosk=kiosk, out=lines.append, scanning=True,
                                                   traffic=self.traffic, keep=self.keep, arq=self.arq))
        return rc, split_leads(lines)

    def test_har_calls_off_the_park_sends_on_the_link_ends_twice_and_gangleri_s_cue_moves_its_transceiver(self):
        g, h = self.stations()
        rc, lines = self.run_scan(g, h)
        self.assertEqual(rc, 0, lines)
        self.assertTrue(g.on, "Gangleri's ALE ANSWER granted in STEPS")
        self.assertIn("PASS gangleri: scans svc; parked on 14BALE; har calls it on 03DALE, in its scan plan and not its park", lines)
        self.assertEqual(h.placed_on, ["03DALE"] * 4, "BOOK's pick: every call went on the picked channel")
        self.assertTrue(any(x.startswith("PASS har: BOOK: ALE call to TESTGA1") for x in lines), lines)
        # The message on the link, Har (A) to Gangleri (B), each step its line, right after the link.
        first = lines.index(traffic_lines("har", "gangleri")[0])
        self.assertEqual(lines[first:first + 10], traffic_lines("har", "gangleri"))
        self.assertRegex(lines[first - 1], r"^MEASURED har: the link-up reads took ")
        self.assertEqual(self.traffic.events, ["prepare", "start", "go", "result", "close"])
        self.assertIn("PASS gangleri: BOOK: Linked to TESTHA1 (it called this station) on N1 (svc)", lines)
        self.assertIn("PASS gangleri: status.scan_cue: the call heard on 03DALE was followed, and the answer went out on "
                      "03DALE: the transceiver moved there from its park", lines)
        self.assertIn("MEASURED gangleri: the cue: the first scanning-call word heard to the retune ordered: 350 ms", lines)
        self.assertIn("MEASURED gangleri: the tune: finished 600 ms after the first word heard, against Tsc 7056 ms "
                      "(6456 ms of Tsc left at most, since the call began before its first word was heard)", lines)
        # In order: the link-up reads, the traffic, r, MAIN's end; 6c; the end key's call and its r; then Incoming (60 s),
        # MAIN's end of the end key's link, and scan_cue.
        trf = at(lines, r"^MEASURED har: the message and its receipt on the link took ")
        took = at(lines, r"^MEASURED har: the link-up reads took ")
        end1 = at(lines, r"^PASS har: BOOK: ALE link to TESTGA1: ended ")
        keep = at(lines, r"^PASS har: the link outlived the old bound \(120 s\) while traffic flowed: ")
        arq = at(lines, r"^PASS har: the message by ARQ: the call: BOOK: ALE call to TESTGA1 \(placed 15:00:03Z\): linked ")
        call2 = at(lines, r"^PASS har: the end key: its call: BOOK: ALE call to TESTGA1 \(placed 15:00:04Z\): linked ")
        end2 = at(lines, r"^PASS har: the end key: BOOK: ALE link to TESTGA1: ended \(pressed F8 F10 x b r y F10 F8\), \d+ s after")
        inc = at(lines, r"Incoming")
        cue = at(lines, r"status\.scan_cue")
        self.assertLess(took, trf)
        self.assertLess(lines.index("PASS gangleri: BOOK: Linked to TESTHA1 (it called this station) on N1 (svc)"), took)
        self.assertEqual([took < trf < end1 < keep < arq < call2, call2 + 1, end2 < inc < cue], [True, end2, True])
        self.assertEqual(self.arq.events, ["prepare", "start", "go", "result", "close"])
        self.assertEqual((g.drops_set, h.drops_set), (["data3", ""], []), "the drop: the called station's, set and cleared")
        self.assertEqual(self.keep.events, ["prepare", "start", "go", "done", "end", "result", "close"])
        ended = [i for i, x in enumerate(lines) if re.match(r"^PASS (har|gangleri): MAIN: ALE link ended: ", x)]
        self.assertEqual(len(ended), 8, lines)
        self.assertTrue(end1 < ended[0] < ended[1] < keep < ended[2] < ended[3] < arq < ended[4] < ended[5] < call2
                        and inc < ended[6] < ended[7] < cue, lines)
        self.assertRegex(lines[inc], r"^PASS gangleri: MAIN: Incoming, the call heard on its scanner from the caller ")
        self.assertEqual((g.screen, g.layer), ("MAIN", "Operate"))

    def test_each_station_reads_the_other_s_frames_over_its_floor_pass_and_measured(self):
        g, h = self.stations()
        rc, lines = self.run_scan(g, h)
        self.assertEqual(rc, 0, lines)
        self.assertIn("PASS gangleri: har's frames read busy here: all 2 at least 8.5 dB over the floor (busy at 4.0 dB)",
                      lines)
        self.assertIn("PASS har: gangleri's frames read busy here: all 1 at least 11.0 dB over the floor (busy at 4.0 dB)",
                      lines)
        m = lines[at(lines, r"^MEASURED gangleri: har's frames over this station's noise floor: ")]
        self.assertRegex(m, r"least 8\.5 dB, median 9\.1 dB, of 2 \(busy at 4\.0 dB over the floor; the least read 54\.0 dB "
                            r"over a floor of 45\.5 dB\), .* a burst reads clear after about 9 s of it")
        self.assertGreater(at(lines, r"^PASS gangleri: har's frames read busy here"), at(lines, r"status\.scan_cue"))

    def test_a_far_station_under_the_busy_threshold_fails_loudly_as_keying_over_it(self):
        """Alex's RF gain at 0 scale (2026-12-01): if Har's signal did not rise with Gangleri's noise, Har's frames read
        about 3 dB over Gangleri's floor, under the 4 dB threshold: Gangleri's modem would key over Har."""
        g, h = self.stations(at_g=(8.5, 3.0))
        rc, lines = self.run_scan(g, h)
        self.assertEqual(rc, 1, lines)
        self.assertIn("FAIL gangleri: har's frames read under the busy threshold here (3.0 dB over the floor, busy at 4.0 "
                      "dB): this station reads the channel clear under har's bursts, so its modem can key over them "
                      "(MIL-STD-188-141B A.5.4.7)", lines)

    def test_no_level_measured_fails_naming_why(self):
        g, h = self.stations(at_g=None, at_h=())
        rc, lines = self.run_scan(g, h)
        self.assertEqual(rc, 1, lines)
        self.assertIn("FAIL gangleri: the level of har's frames here: its controller's status.ale has no rx_level (an "
                      "older gale-rx or ale-link is running)", lines)
        self.assertIn("FAIL har: the level of gangleri's frames here: none of gangleri's frames measured since the leg "
                      "began (0 in status.ale.rx_level)", lines)

    def test_no_cue_on_the_picked_channel_fails_and_every_check_still_runs(self):
        g, h = self.stations(cue=False)
        rc, lines = self.run_scan(g, h)
        self.assertEqual(rc, 1, lines)
        self.assertIn("FAIL gangleri: status.scan_cue: no cue followed on 03DALE (the transceiver did not move to the "
                      "called channel)", lines)
        self.assertTrue(any(re.match(r"^PASS har: BOOK: ALE link to TESTGA1: ended ", x) for x in lines), lines)
        self.assertTrue(any(re.match(r"^PASS har: the end key: BOOK: ALE link to TESTGA1: ended ", x) for x in lines), lines)

    def test_no_incoming_fails_and_the_links_are_still_ended_and_scan_cue_still_read(self):
        g, h = self.stations(incoming=False)
        rc, lines = self.run_scan(g, h)
        self.assertEqual(rc, 1, lines)
        inc = lines.index("FAIL gangleri: MAIN shows no Incoming: the call was not heard on its scanner")
        self.assertLess(inc, at(lines, r"^PASS gangleri: status\.scan_cue: "))
        self.assertTrue(any(re.match(r"^PASS har: BOOK: ALE link to TESTGA1: ended ", x) for x in lines), lines)
        self.assertIn("MEASURED gangleri: the cue: the first scanning-call word heard to the retune ordered: 350 ms", lines)

    def test_a_call_that_does_not_link_still_runs_the_second_call_incoming_and_scan_cue(self):
        """Alex, 2026-12-01: "Have the leg run every check to the end instead of returning at the first failure"."""
        g, h = self.stations(cue=False, incoming=False)
        g.mute = True
        rc, lines = self.run_scan(g, h)
        self.assertEqual(rc, 1, lines)
        self.assertEqual(self.traffic.events, ["prepare", "start", "stop", "result", "close"], "the test told to stop")
        want = ["FAIL har: BOOK: ALE call to TESTGA1 (placed 15:00:01Z): failed: no response",
                "FAIL har: the message on the link: not sent, the call did not link",
                "FAIL har: the link-up reads, its end and MAIN's end: not made, the call did not link",
                "FAIL har: the link past the old bound: the call: BOOK: ALE call to TESTGA1 (placed 15:00:02Z): failed: "
                "no response",
                "FAIL har: the message by ARQ: the call: BOOK: ALE call to TESTGA1 (placed 15:00:03Z): failed: no response",
                "FAIL har: the end key: its call: BOOK: ALE call to TESTGA1 (placed 15:00:04Z): failed: no response",
                "FAIL gangleri: MAIN shows no Incoming: the call was not heard on its scanner",
                "FAIL gangleri: status.scan_cue: no cue followed on 03DALE (the transceiver did not move to the called "
                "channel)"]
        self.assertEqual([x for x in lines if x.startswith("FAIL")], want)
        self.assertEqual(self.keep.events, ["prepare", "start", "stop", "close"], "6b's runner told to stop")
        self.assertEqual(self.arq.events, ["prepare", "start", "stop", "close"], "6c's runner told to stop")
        self.assertEqual(g.drops_set, ["data3", ""], "6c's drop set, and cleared though the call did not link")
        self.assertIn(DROP_CLEARED.replace("har", "gangleri"), lines)
        self.assertEqual(h.placed_on, ["03DALE"] * 4)

    # ---- link quality (#190): a call that never linked, with the stations' evidence, is logged and not failed ----
    LQ = ("LINK QUALITY (to test on air, #190): har to gangleri: {what}: har keyed (the 857Draws unit logged PTT on for 1 "
          "send(s)); gangleri: its ALE controller measured no frame and logged no call")

    class FakeWatch:
        answer, asked = None, []

        def __init__(self, sender, receiver):
            self.sender, self.receiver = sender, receiver

        def begin(self):
            return self

        def judge(self, what, expected=1, kind="110a", **kw):
            type(self).asked.append((self.sender, self.receiver, kind, expected))
            return type(self).answer and type(self).answer.format(what=what)

    def with_watch(self, answer):
        self.FakeWatch.answer, self.FakeWatch.asked = answer, []
        self.addCleanup(setattr, ale_leg, "WATCH", ale_leg.WATCH)
        ale_leg.WATCH = self.FakeWatch

    def test_a_call_that_did_not_link_with_the_stations_evidence_is_link_quality_and_passes(self):
        self.with_watch(self.LQ)
        g, h = self.stations(cue=False, incoming=False)
        g.mute = True
        rc, lines = self.run_scan(g, h)
        self.assertEqual(rc, 0, lines)
        want = self.LQ.format(what="the ALE call did not link and the called station logged no call")
        self.assertIn(want, lines)
        self.assertEqual([x for x in lines if x.startswith("FAIL")], [], "nothing after the call runs without its link")
        self.assertIn("stop", self.traffic.events, "the message runner was told to stop")
        self.assertEqual(self.FakeWatch.asked, [("har", "gangleri", "ale", 1)])
        self.assertEqual(h.placed_on, ["03DALE"], "one call: the leg stopped there")

    def test_a_call_that_did_not_link_without_the_evidence_still_fails_every_check(self):
        self.with_watch(None)
        g, h = self.stations(cue=False, incoming=False)
        g.mute = True
        rc, lines = self.run_scan(g, h)
        self.assertEqual(rc, 1, lines)
        self.assertTrue(any(x.startswith("FAIL har: BOOK: ALE call to TESTGA1") for x in lines), lines)
        self.assertFalse(any("LINK QUALITY" in x for x in lines), lines)
        self.assertEqual(h.placed_on, ["03DALE"] * 4)

    def test_no_channel_but_the_park_fails_before_the_call(self):
        g, h = self.stations()
        self.scan_status["receivers"][0]["scanner"]["trim_channels"] = ["14BALE"]
        rc, lines = self.run_scan(g, h)
        self.assertEqual(rc, 1, lines)
        self.assertIn("FAIL gangleri: no channel to call it on: its scanner names no automatic-control svc channel but its "
                      "park (trim_channels: 1)", lines)
        self.assertEqual(h.placed_on, [], "nothing called")
        self.assertEqual(self.traffic.events, [], "nothing of the traffic starts before anything is on the air")

    def test_a_scanner_not_scanning_fails_before_the_call_naming_its_state(self):
        g, h = self.stations()
        self.scan_status["receivers"][0]["scanner"]["state"] = "wwv"
        rc, lines = self.run_scan(g, h)
        self.assertEqual(rc, 1, lines)
        self.assertEqual(lines[-1], "FAIL gangleri: no channel to call it on: its scanner reads state wwv, not scan, so "
                                    "it would hear no call")
        self.assertEqual(h.placed_on, [], "nothing called")
        self.assertEqual(self.traffic.events, [])

    def test_without_scanning_the_calls_take_the_pick_s_first_row_and_main_is_not_read(self):
        g, h = pair(on=True)
        lines = []
        clock = Clock()
        rc = with_clock(clock, lambda: ale_leg.leg(
            "har", "gangleri", {"gangleri": g, "har": h}, ADDR, on_kiosk=kiosk, out=lines.append,
            traffic=FakeTraffic([g, h], sender="har", receiver="gangleri"),
            keep=FakeTraffic([g, h], sender="har", receiver="gangleri", clock=clock),
            arq=FakeArq([g, h], sender="har", receiver="gangleri")))
        self.assertEqual(rc, 0, lines)
        self.assertEqual(h.placed_on, ["", "", "", ""], "the radio's channel, as now")
        self.assertFalse(any("Incoming" in x or "scan_cue" in x for x in lines), lines)


class ArqTransmitMode(unittest.TestCase):
    def test_selected_mode_brackets_the_call_and_labels_its_result(self):
        self.check_override()

    def test_mismatched_readback_refuses_the_call_and_clears_both(self):
        self.check_override(mismatch=True)

    def test_exception_still_clears_both(self):
        self.check_override(interrupt=True)

    def test_clear_failure_fails_the_step_and_still_clears_the_other_station(self):
        self.check_override(clear_failure=True)

    def test_reply_window_uses_the_selected_long_preamble_and_rate(self):
        at = "2026-12-11T10:26:00.000Z"
        ack = "2026-12-11T10:26:07.000Z"
        sender = {
            "ack_wait_ms": 1000, "data_rate": 600, "ack_timeouts": [],
            "tx": [{"result": "sent", "at": at, "audio_start": at, "done_at": "2026-12-11T10:26:06.500Z",
                    "air_s": 6, "frames": [{"type": "ACK-ONLY", "bytes": 60},
                                           {"type": "DATA-ONLY", "kind": "operator data", "bytes": 60,
                                            "eot": 5, "fsn": 1, "sha256": "data"}]}],
            "rx": [{"source": "live-110a", "result": "to the node", "at": ack, "sha256": "ack",
                    "controller_utc": ale_leg.epoch(ack)}],
        }
        receiver = {
            "tx": [{"result": "sent", "at": ack, "audio_start": ack,
                    "frames": [{"rx_lwe": 2, "sha256": "ack"}]}],
            "rx": [{"source": "live-110a", "result": "to the node", "at": at, "sha256": "data",
                    "controller_utc": ale_leg.epoch(at) + 6.5}],
        }
        self.assertTrue(ale_leg.arq_reply_windows(sender, receiver, at)[0])
        ok, evidence = ale_leg.arq_reply_windows(sender, receiver, at, mode="150L")
        self.assertFalse(ok)
        self.assertIn("5066 least ACK-start margin after advertised EOT -3500.0 ms", evidence)

    def test_turnaround_uses_only_its_own_data_allowance(self):
        turns = [{"ms": 9405, "ack_extra_ms": 31113, "key_end_at": ale_leg.utc(10)},
                 {"ms": 6319, "key_end_at": ale_leg.utc(20)}]
        after = {name: {"ack_wait_ms": 9000, "turnarounds": turns} for name in ("a", "b")}
        self.assertEqual(ale_leg.arq_turnaround_gate("a", "b", after, 0, 30, lambda _: None), 0)
        turns[1]["ms"] = 9405
        self.assertEqual(ale_leg.arq_turnaround_gate("a", "b", after, 0, 30, lambda _: None), 1)

    def test_matrix_case_runs_both_call_directions_even_if_one_fails(self):
        pair = ("gangleri", "har")
        with tempfile.TemporaryDirectory() as root:
            ios = {st: unittest.mock.Mock(logdir=os.path.join(root, st)) for st in pair}
            with patch.object(ale_leg, "LinkSend") as runner, patch.object(ale_leg, "grant_answer", return_value=0), \
                    patch.object(ale_leg, "arq_link", side_effect=(1, 0)) as link:
                rc = ale_leg.arq_matrix_case(*pair, ios, {}, None, self.fail, {st: "ON" for st in pair},
                                             "scan-pick", "600L", True)
            self.assertEqual(rc, 1)
            self.assertEqual([call.args[:2] for call in link.call_args_list], [pair, pair[::-1]])
            self.assertEqual([call.args[4] for call in link.call_args_list], ["scan-pick", None])
            self.assertEqual([call.kwargs["arq_mode"] for call in link.call_args_list], ["600L", "600L"])
            self.assertTrue(all(call.kwargs["sis_delivery"] for call in runner.call_args_list))
            self.assertEqual(runner.return_value.close.call_count, 2)

    def check_override(self, mismatch=False, interrupt=False, clear_failure=False):
        pair = ("gangleri", "har")
        events, lines = [], []
        modes = {st: None for st in pair}

        def ctl(st, req):
            if req["cmd"] == "status":
                return {"arq": {"tx_mode": {"setting": modes[st] or "600S",
                                            "from": "request" if modes[st] else "conf"}}}
            mode = req["mode"]
            events.append((st, mode))
            if clear_failure and not mode and st == pair[0]:
                raise RuntimeError("clear failed")
            modes[st] = None if mismatch and st == pair[1] else mode
            return {"ok": True}

        def case(caller, called, ios, addrs, pick, on_kiosk, out, runner, reply_windows, arq_mode):
            events.append("call")
            self.assertEqual(list(modes.values()), ["600L", "600L"])
            self.assertEqual(arq_mode, "600L")
            if interrupt:
                raise KeyboardInterrupt()
            out("MEASURED a measurement")
            return 0

        def run():
            return ale_leg.arq_link(*pair, dict(zip(pair, pair)), {}, None, None, lines.append, None,
                                    arq_mode="600L")

        with patch.object(ale_leg, "ctl", ctl), patch.object(ale_leg, "arq_with_drop", case):
            if interrupt:
                with self.assertRaises(KeyboardInterrupt):
                    run()
            else:
                self.assertEqual(run(), int(mismatch or clear_failure))
        self.assertEqual(events, [(st, "600L") for st in pair] + ([] if mismatch else ["call"])
                         + [(st, "") for st in pair])
        if not (mismatch or interrupt or clear_failure):
            self.assertIn("MEASURED a measurement [ARQ mode 600L]", lines)
            self.assertIn("ARQ 600L gangleri to har: PASS", lines)


class ArqDataLinkQuality(unittest.TestCase):
    def case(self, events, keyed=True, error="ARQ delivery failed: the far station's node did not respond"):
        g, h = pair(on=True)
        runner = FakeArq([g, h], result="B's inbox shows it", code=1)
        runner.sis_delivery = True
        runner.res["steps"][-1]["error"] = error

        def stamp(sec):
            return ale_leg.utc(KEEP_T0 + sec)

        def result():
            ale_leg.now.t += 250
            g.arq["link"]["setup_ms"] = 5000
            for i, sec in enumerate((10, 35, 60, 93)):
                h.arq["tx"].append({"at": stamp(sec), "result": "sent", "frames": [{"type": "ACK-ONLY"}]})
                g.arq["rx"].append({"at": stamp(sec + 1), "type": "ACK-ONLY", "result": "to the node"})
            for fsn, sec in enumerate((50, 82, 119, 161, 229)):
                g.arq["tx"].append({"at": stamp(sec), "key_at": stamp(sec - 5),
                                    "result": "sent" if keyed else "refused",
                                    "frames": [{"type": "DATA-ONLY", "kind": "operator data", "fsn": fsn}]})
            h.arq["test_drop"]["dropped"] = [{"at": stamp(119), "type": "DATA-ONLY", "fsn": 2}]
            h.arq["ale_ends"] = [{"at": stamp(191)}]
            return FakeTraffic.result(runner)

        runner.result = result
        lines = []
        ale_leg.REFUSED_AFTER_R.clear()
        with tempfile.TemporaryDirectory() as home:
            folder = os.path.join(home, ".local/share/greybeard-ale/private/rx-sched")
            os.makedirs(folder)
            with open(os.path.join(folder, "gale-rx.log"), "w") as log:
                for sec in (9, 34, 50, 82, 119):
                    print(json.dumps(dict(t=stamp(sec), event="live-burst", ok=True, to="5066 node")), file=log)
                print(json.dumps(dict(t=stamp(119), event="arq-test-drop", kind="DATA-ONLY")), file=log)
                for sec, event in events:
                    print(json.dumps(dict(event, t=stamp(sec))), file=log)

            def run(argv, **kw):
                return subprocess.run([sys.executable, *argv[argv.index("-I"):]], env=dict(os.environ, HOME=home), **kw)

            probe = ale_leg.lq.Probe(run)
            probe.mark = lambda station: {}
            with patch.object(ale_leg, "WATCH", lambda a, b: ale_leg.lq.Watch(a, b, probe)), \
                    patch.object(ale_leg, "read_ale_reply_window", return_value=0), \
                    patch.object(ale_leg, "arq_tx_mode", return_value=(True, "ok")):
                rc = with_clock(Clock(), lambda: ale_leg.arq_link(
                    "gangleri", "har", {"gangleri": g, "har": h}, ADDR, None, kiosk, lines.append,
                    runner, reply_windows=True, arq_mode="75S"))
        return rc, lines

    failed = (161, dict(event="live-burst", ok=False, why="live modem did not verify the burst (decode-failed)"))
    withheld = (161, dict(event="arq-withheld"))

    def test_drop_then_decode_miss_loses_link(self):
        for events in ([self.failed, self.withheld],
                       [self.withheld, (161, dict(event="live-burst", ok=False, to="withheld"))]):
            rc, lines = self.case(events)
            self.assertEqual(rc, 0, lines)
            miss, = [line for line in lines if ale_leg.lq.is_line(line)]
            for word in ("5 decoded", "1 missed", "data3", ale_leg.utc(KEEP_T0 + 161), "ok=False", "arq-withheld"):
                self.assertIn(word, miss)
            self.assertIn("ARQ 75S gangleri to har: LINK QUALITY (#190)", lines)
            self.assertFalse(any(line.startswith("FAIL ") for line in lines))

    def test_drop_alone_verified_silence_or_incomplete_evidence_fails(self):
        for events in ([], [self.withheld], [self.failed], [(161, dict(event="live-burst", ok=True))],
                       [self.failed, (180, self.withheld[1])],
                       [(161, dict(event="live-burst", ok=False, why="core refused")), self.withheld],
                       [(210, self.failed[1]), (210, self.withheld[1])]):
            with self.subTest(events=events):
                rc, lines = self.case(events)
                self.assertEqual(rc, 1, lines)
                self.assertFalse(any(ale_leg.lq.is_line(line) for line in lines))

    def test_unkeyed_or_other_error_fails_even_with_miss(self):
        for kw in (dict(keyed=False), dict(error="screen failed")):
            rc, lines = self.case([self.failed, self.withheld], **kw)
            self.assertEqual(rc, 1, lines)
            self.assertFalse(any(ale_leg.lq.is_line(line) for line in lines))


class CasLinkQuality(unittest.TestCase):
    def case(self, caller="gangleri", mode="2400S", second=0, refused=False, screen=False, final=False):
        g, h = pair(on=True)
        called = "har" if caller == "gangleri" else "gangleri"
        runner = FakeArq([g, h], caller, called, result="B's inbox shows it", code=1)
        runner.sis_delivery = True
        runner.res["steps"][-1]["error"] = "screen failed" if screen else "the core has msg in: not within 60000 ms"

        air = 11 if mode.endswith("L") else 3
        if final:
            runner.res["steps"][-1]["error"] = (
                "TESTHC: TESTGC-4 is failed (ARQ delivery failed: not delivered: the far station's node did not "
                "respond): a final state ends the wait at once")

        def tx(sec, typ):
            return {"at": ale_leg.utc(KEEP_T0 + sec), "result": "sent", "frames": [{"type": typ}], "mode": mode,
                    "audio_start": ale_leg.utc(KEEP_T0 + sec + 1), "air_s": air,
                    "ordered_at": ale_leg.utc(KEEP_T0 + sec), "ptt_on": ale_leg.utc(KEEP_T0 + sec + 0.9)}

        def result():
            ale_leg.now.t += 60
            typ = "PHYSICAL LINK REQUEST"
            if caller == "har":
                h.arq["tx"].append(tx(2, typ))
                g.arq["rx"].append({"at": ale_leg.utc(KEEP_T0 + 4 + air), "type": typ, "result": "to the node"})
                typ = "PHYSICAL LINK ACCEPTED"
            first = 7 + air
            g.arq["tx"].extend([tx(first, typ), tx(first + 20, typ)])
            if refused:
                g.arq["tx"][-1]["result"] = "refused"
            return FakeTraffic.result(runner)

        runner.result = result
        probe = unittest.mock.Mock()
        probe.mark.return_value = {}
        probe.window.side_effect = [{"bursts": [{"bytes": 0, "mode": mode}]},
                                    {"bursts": [{"bytes": second, "mode": mode}]} if second is not None else {"bursts": []}]
        lines = []
        ale_leg.REFUSED_AFTER_R.clear()
        with patch.object(ale_leg, "WATCH", lambda a, b: ale_leg.lq.Watch(a, b, probe)), \
                patch.object(ale_leg, "read_ale_reply_window", return_value=0), \
                patch.object(ale_leg, "arq_tx_mode", return_value=(True, "ok")):
            rc = with_clock(Clock(), lambda: ale_leg.arq_link(
                caller, called, {"gangleri": g, "har": h}, ADDR, None, kiosk, lines.append,
                runner, reply_windows=True, arq_mode=mode))
        return rc, lines, probe

    def test_each_missing_request_or_acceptance_needs_its_own_burst(self):
        for caller, mode, typ in (("gangleri", "2400S", "PHYSICAL LINK REQUEST"),
                                  ("har", "2400L", "PHYSICAL LINK ACCEPTED")):
            rc, lines, probe = self.case(caller, mode)
            self.assertEqual(rc, 0, lines)
            miss, = [s for s in lines if ale_leg.lq.is_line(s)]
            for word in ("gangleri to har", typ, mode, "CAS-1", "delivered no bytes"):
                self.assertIn(word, miss)
            self.assertEqual(len(probe.window.call_args_list), 2)
            air = 11 if mode.endswith("L") else 3
            for call, sec in zip(probe.window.call_args_list, (7 + air, 27 + air)):
                station, start, end = call.args
                self.assertEqual(station, "har")
                self.assertTrue(KEEP_T0 + sec <= start < KEEP_T0 + sec + 1 + air < end < KEEP_T0 + sec + air + 7)
            self.assertFalse(any(s.startswith("FAIL ") for s in lines))
            self.assertEqual(sum(s.startswith("MEASURED ") for s in lines), 9)
            skipped = " ".join(s for s in lines if s.startswith("not run:"))
            for word in ("B's inbox", ale_leg.SIS_STEP_DELIVERED, "drop", "resend", "receipt", "ACK timing"):
                self.assertIn(word, skipped)
            self.assertIn("test drop cleared", " ".join(lines))

    def test_long_interleave_node_failure_judges_each_send(self):
        for mode in ("2400L", "75L"):
            for caller in ("gangleri", "har"):
                with self.subTest(mode=mode, caller=caller):
                    rc, lines, probe = self.case(caller, mode, final=True)
                    self.assertEqual(rc, 0, lines)
                    miss, = [s for s in lines if ale_leg.lq.is_line(s)]
                    self.assertIn(f"CAS-1 set-up for ARQ {mode}", miss)
                    self.assertFalse(any(s.startswith("FAIL ") for s in lines))
                    self.assertEqual(probe.window.call_count, 2)
                    for call, sec in zip(probe.window.call_args_list, (18, 38)):
                        _, start, end = call.args
                        self.assertTrue(start < KEEP_T0 + sec + 12 < end < KEEP_T0 + sec + 20)

    def test_final_state_without_decoder_proof_names_the_missing_burst(self):
        rc, lines, _ = self.case(mode="2400L", final=True, second=None)
        self.assertEqual(rc, 1)
        failure, = [s for s in lines if s.startswith("FAIL ") and "CAS-1 set-up" in s]
        self.assertIn("har logged no burst", failure)
        self.assertFalse(any(ale_leg.lq.is_line(s) for s in lines))

    def test_no_credit_for_another_retry_or_a_screen_failure(self):
        for args, why in (({"second": None}, "logged no burst"), ({"second": 12}, "delivered 1 burst"),
                          ({"refused": True}, "keyed"), ({"screen": True}, "screen failed")):
            rc, lines, _ = self.case(**args)
            self.assertEqual(rc, 1)
            failures = " ".join(s for s in lines if s.startswith("FAIL "))
            self.assertIn(why, failures)
            if args.get("screen"):
                self.assertIn("no inbox timeout or ARQ node non-response reported", failures)
            self.assertFalse(any(ale_leg.lq.is_line(s) for s in lines))


class ArqAckTimeoutIsLinkQuality(unittest.TestCase):
    """choice 6 run 20261211T101150Z: gangleri's data ACK reached har below the 110A gate (2.1 dB), har's node waited
    it out and resent; the timing check's unexpected ACK timeout is link quality (#190) when har's decoder delivered
    fewer of gangleri's bursts than gangleri keyed."""

    class W:
        def __init__(self, answer):
            self.answer, self.asked = answer, []

        def judge(self, what, expected=1, kind="110a", **kw):
            self.asked.append((what, expected, kind))
            return self.answer

    GANGLERI = {"tx": [{"result": "sent", "at": "2026-12-11T10:26:00Z"}, {"result": "sent", "at": "2026-12-11T10:26:30Z"},
                       {"result": "sent", "at": "2026-12-11T10:20:00Z"}, {"result": "refused", "at": "2026-12-11T10:26:40Z"}]}

    def test_observation_timeout_comes_from_the_nodes_own_timers(self):
        node = dict(ack_wait_ms=9000, link_timeout_ms=120000, confirm_wait_ms=60000, max_segment=200)
        self.assertEqual(ale_leg.arq_observe_ms(node), 120000 + 60000 + ale_leg.OBSERVE_MARGIN_MS)
        self.assertEqual(ale_leg.arq_observe_ms(dict(node, confirm_wait_ms=1000, link_timeout_ms=2000)),
                         3000 + ale_leg.OBSERVE_MARGIN_MS)
        self.assertEqual(ale_leg.arq_observe_ms({}), 180000 + ale_leg.OBSERVE_MARGIN_MS)  # node defaults
        # no size, segment or attempt arithmetic and no cap: the payload does not enter it
        self.assertFalse(hasattr(ale_leg, "arq_confirm_ms"))

    def test_late_node_confirmations_after_the_old_60_s_pass(self):
        g, h = pair(on=True)
        runner = FakeArq([g, h])

        def result():
            res = FakeArq.result(runner)
            for step in (s for s in runner.res["steps"] if "ARQ confirmed" in s["name"]):
                step.update(ms=66392, ok=True)  # the node confirmed after the old 60 s: the walk waited for it
            self.assertTrue(all(ms > 66392 for ms in runner.confirm_ms))
            ale_leg.now.t += 133
            return res

        runner.result = result
        lines = []
        ale_leg.REFUSED_AFTER_R.clear()
        rc = with_clock(Clock(), lambda: ale_leg.arq_link(
            "gangleri", "har", {"gangleri": g, "har": h}, ADDR, None, kiosk, lines.append, runner))
        self.assertEqual(rc, 0, lines)
        self.assertEqual(sum(line.startswith("PASS ") and "ARQ confirmed" in line for line in lines), 2)

    def confirm_case(self, delivered=False, rejected=True, receipt=True, state="not delivered"):
        g, h = pair(on=True)
        step = ("B's MSG-VIEW: ARQ confirmed the receipt's link transfer" if receipt else
                "A's MSG-VIEW: ARQ confirmed the link transfer")
        runner = FakeArq([g, h], result=step, code=1)
        runner.sis_delivery = True

        def result():
            base = ale_leg.now()
            res = FakeArq.result(runner)
            h.arq["tx"].append({"at": ale_leg.utc(base + 59), "result": "sent", "frames": data(0)})
            if not delivered:
                (h if receipt else g).arq["requests"][-1]["state"] = state
            return res

        runner.result = result
        probes = {}

        def watch(sender, receiver):
            probe = probes[sender] = unittest.mock.Mock()
            probe.mark.side_effect = [{"key_used": 1}, {}, {"key_used": 5}]
            probe.window.return_value = {"bursts": [{"bytes": 0, "verdict": "quality-rejected"}]
                                         if rejected else [{"bytes": 12}] * 4}
            return ale_leg.lq.Watch(sender, receiver, probe, clock=ale_leg.now)

        lines = []
        ale_leg.REFUSED_AFTER_R.clear()
        with patch.object(ale_leg, "WATCH", watch):
            rc = with_clock(Clock(), lambda: ale_leg.arq_link(
                "gangleri", "har", {"gangleri": g, "har": h}, ADDR, None, kiosk, lines.append, runner))
        return rc, lines, probes

    def test_confirm_timeout_needs_proven_quality_loss_in_transfer_direction(self):
        for receipt in (False, True):
            rc, lines, probes = self.confirm_case(receipt=receipt)
            self.assertEqual(rc, 0, lines)
            self.assertTrue(any(ale_leg.lq.is_line(line) for line in lines))
            self.assertFalse(any(line.startswith("FAIL ") for line in lines))
            self.assertEqual(probes["har" if receipt else "gangleri"].window.call_args.kwargs["kind"], "arq-data")
        self.assertEqual(self.confirm_case(rejected=False)[0], 1)

    def test_node_reject_is_judged_as_a_reject_not_an_observation(self):
        rc, lines, _ = self.confirm_case(state="not delivered", rejected=False)
        self.assertEqual(rc, 1, lines)
        self.assertTrue(any(line.startswith("FAIL ") for line in lines))
        self.assertFalse(any(line.startswith("observation timeout") for line in lines))

    def test_observation_timeout_reports_the_request_state_never_fail(self):
        for receipt in (False, True):
            rc, lines, probes = self.confirm_case(state="with the node", receipt=receipt)
            self.assertEqual(rc, 1, "an observation timeout never ends green")
            seen = [line for line in lines if line.startswith("observation timeout ")]
            self.assertEqual(len(seen), 1, lines)
            self.assertIn("last request state: with the node", seen[0])
            self.assertFalse(any(line.startswith("FAIL ") for line in lines), lines)
            self.assertFalse(any(ale_leg.lq.is_line(line) or "link" in line and "lost" in line for line in lines))
            self.assertFalse(any(p.window.called for p in probes.values()))  # not link loss: no quality watch asked

    def test_the_mode_table_never_records_an_observation_timeout_as_a_pass(self):
        seen = []
        verdict = ale_leg.mode_table.Verdict(seen.append)
        verdict("observation timeout gangleri: the message by ARQ: last request state: awaiting ACK")
        self.assertTrue(verdict.failure.startswith("observation timeout "))
        with patch.object(ale_leg.mode_table, "record") as record:
            verdict.save("ARQ 600S", "gangleri", 1)
        self.assertFalse(record.call_args.args[2])

    def test_delivered_but_silent_events_fails_even_with_quality_loss(self):
        for receipt in (False, True):
            rc, lines, probes = self.confirm_case(delivered=True, receipt=receipt)
            self.assertEqual(rc, 1)
            self.assertTrue(any(line.startswith("FAIL ") and "MSG-VIEW" in line for line in lines))
            self.assertFalse(any(ale_leg.lq.is_line(line) for line in lines))

    def late_inbox(self, rejected, how="ok"):
        g, h = pair(on=True)
        runner = FakeArq([g, h], result="B's inbox shows it", code=1, how=how)
        runner.sis_delivery = True
        runner.res["steps"][-1]["error"] = "the core has msg in: not within 60000 ms"

        def result():
            base = ale_leg.now()
            res = FakeArq.result(runner)
            g.arq["tx"].insert(1, dict(g.arq["tx"][1], at=ale_leg.utc(base + 34)))
            g.arq["ack_timeouts"] = [{"at": ale_leg.utc(base + 35), "fsns": [0]}]
            h.arq["ack_timeouts"] = []
            h.arq["requests"].clear()
            for tx in h.arq["tx"]:
                for frame in tx["frames"]:
                    frame["bytes"] = 12
            return res

        runner.result = result

        def watch(sender, receiver):
            probe = unittest.mock.Mock()
            probe.mark.side_effect = [{"key_used": 1}, {}, {"key_used": 5}]
            bursts = [{"bytes": 12}, {"bytes": 12}]
            if receiver == "har":
                bursts.insert(0, {"burst": 17, "bytes": 0, "verdict": "quality-rejected", "snr_db": 4.6}
                              if rejected else {"bytes": 12})
            probe.window.return_value = {"bursts": bursts}
            return ale_leg.lq.Watch(sender, receiver, probe, clock=ale_leg.now)

        lines = []
        ale_leg.REFUSED_AFTER_R.clear()
        with patch.object(ale_leg, "WATCH", watch), patch.object(ale_leg, "read_ale_reply_window", return_value=0), \
                patch.object(ale_leg, "arq_tx_mode", return_value=(True, "ok")):
            rc = with_clock(Clock(), lambda: ale_leg.arq_link(
                "gangleri", "har", {"gangleri": g, "har": h}, ADDR, None, kiosk, lines.append,
                runner, reply_windows=True, arq_mode="600S"))
        return rc, lines

    def test_arq_rejection_uses_snr_from_same_undecoded_carrier(self):
        with tempfile.TemporaryDirectory() as home:
            root = os.path.join(home, "greybeard-ale")
            logs = os.path.join(root, "local", "live-110a", "fake")
            os.makedirs(logs)
            with open(os.path.join(logs, "events.jsonl"), "w") as f:
                print(json.dumps(dict(event="burst", burst=17, mode="600S", wall=105, carrier_sample_utc=100,
                                      modem_verdict="quality-rejected", bytes=0)), file=f)
            os.makedirs(os.path.join(root, "tools"))
            with open(os.path.join(root, "tools", "gale_rx.py"), "w") as f:
                f.write("def private_dir(): return None\ndef load_conf(path): return {}\n")
            with open(os.path.join(root, "tools", "burst_meta.py"), "w") as f:
                f.write("""import sqlite3
def utc(sample): return sample
def database(rx, conf, read):
    assert read
    db = sqlite3.connect(':memory:')
    db.execute('CREATE TABLE bursts(utc, source, direction, decoded, mode, snr_db)')
    db.executemany("INSERT INTO bursts VALUES (?, 'live', 'rx', ?, '600S', ?)",
                   [(99, 0, 8), (100, 1, 9), (100, 0, 4.6)])
    return db
""")
            result = subprocess.run([sys.executable, "-I", "-", "arq-data", "90", "110"],
                                    input=ale_leg.lq.STATION_PY, env=dict(os.environ, HOME=home),
                                    text=True, capture_output=True, check=True)
            self.assertEqual(json.loads(result.stdout)["bursts"][0]["snr_db"], 4.6)

    def test_rejected_first_data_burst_delays_inbox_and_prevents_receipt(self):
        rc, lines = self.late_inbox(True)
        self.assertEqual(rc, 0, lines)
        miss, = [line for line in lines if ale_leg.lq.is_line(line)]
        for word in ("burst 17", "quality-rejected", "SNR 4.6 dB", "inbox"):
            self.assertIn(word, miss)
        self.assertFalse(any(line.startswith("FAIL ") for line in lines))
        self.assertIn("not run: har: receipt confirmation", " ".join(lines))

    def test_late_inbox_with_all_bursts_delivered_fails(self):
        rc, lines = self.late_inbox(False)
        self.assertEqual(rc, 1)
        self.assertFalse(any(ale_leg.lq.is_line(line) for line in lines))
        self.assertIn("FAIL gangleri to har: unexpected data ACK timeout", " ".join(lines))

    def test_late_inbox_does_not_excuse_unconfirmed_transfer(self):
        rc, lines = self.late_inbox(True, "unconfirmed")
        self.assertEqual(rc, 1)
        self.assertIn("FAIL gangleri: the message by ARQ: its node confirmed", " ".join(lines))

    def test_150l_each_ack_wait_needs_its_own_link_quality_proof(self):
        for missing in (False, True):
            g, h = pair(on=True)
            for station in (g, h):
                station.arq["ack_timeouts"] = [{"at": ale_leg.utc(KEEP_T0 + 50), "fsns": [0]}]

            def watch(sender, receiver):
                probe = unittest.mock.Mock()
                probe.mark.side_effect = [{"key_used": 44}, {}, {"key_used": 65}]
                probe.window.return_value = None if missing and receiver == "gangleri" else {"bursts": [{"bytes": 0}]}
                return ale_leg.lq.Watch(sender, receiver, probe)

            lines = []
            ale_leg.REFUSED_AFTER_R.clear()
            with patch.object(ale_leg, "WATCH", watch), patch.object(ale_leg, "read_ale_reply_window", return_value=0), \
                    patch.object(ale_leg, "arq_tx_mode", return_value=(True, "ok")):
                rc = with_clock(Clock(), lambda: ale_leg.arq_link(
                    "gangleri", "har", {"gangleri": g, "har": h}, ADDR, None, kiosk, lines.append,
                    FakeArq([g, h]), reply_windows=True, arq_mode="150L"))
            self.assertEqual(rc, int(missing), lines)
            misses = [line for line in lines if ale_leg.lq.is_line(line)]
            self.assertEqual(len(misses), 1 if missing else 2)
            self.assertIn("har's node waited out a data ACK from gangleri", misses[-1])
            self.assertTrue(any(line.startswith("MEASURED har: turnarounds") for line in lines))
            self.assertTrue(any(line.startswith("MEASURED gangleri: resends") for line in lines))
            if missing:
                failure, = [line for line in lines if line.startswith("FAIL ")]
                self.assertIn("gangleri's node waited out a data ACK from har", failure)
                self.assertIn("missing decoder evidence from gangleri", failure)
            else:
                self.assertIn("ARQ 150L gangleri to har: LINK QUALITY (#190)", lines)

    def test_75l_ack_keyed_with_flat_key_count(self):
        def stamp(t):
            return "2026-12-14T15:" + t + "Z"

        since = stamp("35:00.000")
        tx = [{"at": stamp(order), "result": "sent", "key_at": stamp(key), "done_at": stamp(done)}
              for order, key, done in [("35:10.632", "35:10.800", "35:25.928"),
                                       ("36:00.834", "36:01.000", "36:16.557")]]
        probe = unittest.mock.Mock()
        probe.mark.return_value = {"key_used": 44}
        probe.window.return_value = {"bursts": [{"bytes": 24}]}

        def judge():
            ticks = iter([ale_leg.epoch(since), ale_leg.epoch(stamp("36:39.898"))])
            watch = ale_leg.lq.Watch("gangleri", "har", probe, clock=lambda: next(ticks)).begin()
            return ale_leg.arq_ack_miss(watch, "har", "gangleri", {"tx": tx}, since,
                                        ["unexpected data ACK timeout"])

        miss = judge()
        self.assertTrue(miss and ale_leg.lq.is_line(miss), miss)
        self.assertIn("gangleri keyed", miss)
        probe.window.return_value["bursts"].append({"bytes": 24})
        self.assertIsNone(judge(), "both ACKs decoded")
        probe.window.return_value["bursts"].pop()
        saved = probe.window.return_value
        probe.window.return_value = None
        self.assertIsNone(judge(), "missing decoder evidence")
        probe.window.return_value = saved
        for burst in tx:
            del burst["key_at"]
        events = [{"at": ale_leg.epoch(b["done_at"]), "event": "arq-frame-done", "ok": True} for b in tx]
        probe.arq_events.return_value = events
        self.assertIn("arq-frame-done", judge())
        events[-1]["ok"] = False
        self.assertIsNone(judge(), "the earlier key cannot prove the second send")

    def test_an_unexpected_ack_timeout_asks_the_rule_for_every_ack_burst_the_far_station_keyed(self):
        w = self.W("LINK QUALITY (to test on air, #190): x")
        got = ale_leg.arq_ack_miss(w, "har", "gangleri", self.GANGLERI, "2026-12-11T10:25:00Z", ["unexpected data ACK timeout"])
        self.assertEqual(got, "LINK QUALITY (to test on air, #190): x")
        self.assertEqual(w.asked, [("the message by ARQ: har's node waited out a data ACK from gangleri", 2, "110a")])

    def test_any_other_timing_failure_or_no_rule_or_no_send_still_fails(self):
        w = self.W("LINK QUALITY (to test on air, #190): x")
        self.assertIsNone(ale_leg.arq_ack_miss(w, "har", "gangleri", self.GANGLERI, "2026-12-11T10:25:00Z",
                                               ["node ACK timeout evidence is missing"]))
        self.assertIsNone(ale_leg.arq_ack_miss(None, "har", "gangleri", self.GANGLERI, "2026-12-11T10:25:00Z",
                                               ["unexpected data ACK timeout"]))
        self.assertIsNone(ale_leg.arq_ack_miss(w, "har", "gangleri", {"tx": []}, "2026-12-11T10:25:00Z",
                                               ["unexpected data ACK timeout"]))
        self.assertEqual(w.asked, [])


class ScanPickFollowsThePark(unittest.TestCase):
    """The call goes on the next automatic-control channel after the park, in the plan's order (Alex, 2026-12-11:
    "lets setup on some higher frews"): a park on 14BALE calls on 18AALE, not on the plan's first channel."""
    AUTO = ["03DALE", "07DALE", "10DALE", "14BALE", "18AALE", "21BALE", "24BALE", "28BALE"]

    def pick(self, park):
        io = type("IO", (), {"ctl": None, "ctl_status": lambda self: {
            "radios": [{"transmit": True, "radioChannel": park}]}})()
        keep = aw.line_call
        aw.line_call = lambda addr, req, timeout=20: {"receivers": [{"services": ["svc"], "scanner": {
            "state": "scan", "trim_channels": self.AUTO}}]}
        try:
            return ale_leg.scan_pick(io)[0]
        finally:
            aw.line_call = keep

    def test_a_higher_park_calls_on_the_next_band_up(self):
        self.assertEqual(self.pick("14BALE"), "18AALE")

    def test_the_low_park_still_calls_on_07dale(self):
        self.assertEqual(self.pick("03DALE"), "07DALE")

    def test_the_last_channel_wraps_to_the_first(self):
        self.assertEqual(self.pick("28BALE"), "03DALE")


class Walk(unittest.TestCase):
    def test_the_grant_the_call_the_message_on_the_link_the_reads_the_end_then_the_end_key_on_its_own(self):
        a, b = pair()
        t = FakeTraffic([a, b])
        rc, lines = run(a, b, t)
        self.assertEqual(rc, 0, lines)
        self.assertTrue(b.on, "STEPS granted ALE ANSWER")
        self.assertEqual(lines[:2], ["PASS gangleri: SETTINGS reads ALE answers ON (pressed " + " ".join(READ_KEYS) + ")",
                                     "PASS har: SETTINGS reads ALE answers off (pressed " + " ".join(READ_KEYS) + ")"])
        self.assertRegex(lines[2], r"^PASS har: STEPS granted ALE ANSWER; steps confirms it \(pressed F8 F10 x p Home "
                                   r"(ArrowDown ){2}Enter text:ALE ANSWER Enter y F10 F8\)$")
        self.assertRegex(lines[3], r"^PASS gangleri: BOOK: ALE call to TESTHA1 \(placed 15:00:01Z\): linked on N1 \(svc\); "
                                   r"reply started 1043\.5 ms after the call \(Twr 1306\.7 ms; reads early by at most 4\.0 ms; "
                                   r"not counted: the receive path, the call's player start-up\) "
                                   r"\(pressed F8 F10 x b Home l Home Enter y F10 F8\)$")
        self.assertEqual(lines[4], "PASS gangleri: BOOK: the reply started 1043.5 ms after the call; with the 4.0 ms it can "
                                   "read early, by 1047.5 ms at the latest, within Twr 1306.7 ms (259.2 ms to spare); not "
                                   "counted: the receive path, the call's player start-up")
        # MAIN on both kiosks shows the link up (MIL-STD-188-141B A.5.5.3.4), and ale_calls confirms each.
        self.assertEqual(lines[5:7], MAIN_UP)
        self.assertEqual(lines[7], "PASS har: BOOK: Linked to TESTGA1 (it called this station) on N1 (svc)")
        # Har's answer, phase by phase, read from its BOOK line for the call: MEASURED lines, never a gate.
        self.assertEqual(lines[8:16], MEASURED_ANSWER)
        self.assertRegex(lines[16], r"^MEASURED gangleri: the link-up reads took \d+ s, ending \d+ s after BOOK showed the link$")
        # The message on the link, the caller (A) to the called station (B), from the screens, and its receipt.
        self.assertEqual(lines[17:27], traffic_lines("gangleri", "har"))
        self.assertRegex(lines[27], r"^MEASURED gangleri: the message and its receipt on the link took 15 s of steps, "
                                    r"ending \d+ s after BOOK showed the link$")
        self.assertEqual(t.events, ["prepare", "start", "go", "result", "close"])
        self.assertEqual(lines[28], "PASS gangleri: BOOK: ALE link to TESTHA1: ended (pressed F8 F10 x b r y F10 F8)")
        # MAIN on both kiosks shows the end (A.5.5.3.5), with when and why; ale_calls confirms each.
        self.assertEqual(lines[29:31], MAIN_ENDED)
        # 6b. The link past the old bound: a call, the round trip again and again on it for LEG_KEEP_S, the link read
        # still up past 120 s, then r at once; MAIN's end at both (Alex, 2026-12-01: a link ends only on Twa, the end
        # key or the peer's TWAS).
        want = keep_lines("gangleri", "har")
        for i, rx in enumerate(want):
            self.assertRegex(lines[31 + i], rx)
        k = 31 + len(want)
        self.assertEqual(lines[k:k + 2], MAIN_ENDED)
        # issue #95: no ARQ key at either station started after its link's end, read once MAIN shows the end
        for i, st in enumerate(("gangleri", "har")):
            self.assertRegex(lines[k + 2 + i], rf"^PASS {st}: the link past the old bound: no ARQ key started after the "
                                               r"link's end \(its end [0-9:.]+; 13 keys on the link\)$")
        k += 2
        self.assertEqual(t.events, ["prepare", "start", "go", "result", "close"])
        # 6c. A message by ARQ on the link: the drop set, a call, the walk's steps, r, the resend gate and the MEASURED
        # lines from both controllers, MAIN's end at both, then the drop cleared.
        want = arq_lines()
        for i, rx in enumerate(want):
            self.assertRegex(lines[k + 2 + i], rx)
        k = k + 2 + len(want)
        self.assertEqual(lines[k:k + 2], MAIN_ENDED)
        for i, st in enumerate(("gangleri", "har")):
            self.assertRegex(lines[k + 2 + i], rf"^PASS {st}: the message by ARQ: no ARQ key started after the link's "
                                               r"end \(its end [0-9:.]+; \d+ keys on the link\)$")
        del lines[k + 2:k + 4]
        self.assertEqual(lines[k:k + 3], MAIN_ENDED + [DROP_CLEARED])
        self.assertEqual(b.drops_set, ["data3", ""])
        k += 1
        # Nothing refused at either station since 6c's r (issue #90), read before the end key's call.
        self.assertEqual(lines[k + 2:k + 4], [f"PASS {st}: the end key: nothing refused after the r before it, up to "
                                              f"this call" for st in ("gangleri", "har")])
        k += 2
        # The end key on its own: one more call, and r the moment BOOK shows it linked, no read between.
        self.assertRegex(lines[k + 2], r"^PASS gangleri: the end key: its call: BOOK: ALE call to TESTHA1 \(placed "
                                       r"15:00:04Z\): linked on N1 \(svc\); reply started .* \(pressed F8 F10 x b Home l "
                                       r"Home Enter y F10 F8\)$")
        self.assertRegex(lines[k + 3], r"^PASS gangleri: the end key: BOOK: ALE link to TESTHA1: ended \(pressed F8 F10 x b "
                                       r"r y F10 F8\), \d+ s after BOOK showed the link$")
        self.assertEqual(lines[k + 4:], MAIN_ENDED)
        # 8e. each station's PTT lead over its keys in the leg, last (docs/test-procedure.md, "The PTT lead")
        self.assertEqual(LEADS, lead_lines())
        self.assertFalse(any("not yet on the air" in x for x in lines), "the reply window is read from the screen")
        self.assertEqual(b.links, [], "the link ended")
        self.assertEqual([c[2] for c in a.calls], ["ended"] * 4)
        for s in (a, b):
            self.assertEqual((s.screen, s.layer, s.q), ("MAIN", "Operate", None), "each kiosk is left home")

    # ---- 6c: a message by ARQ on the link (Alex, 2026-12-01: the resend proven by the called station's test drop)
    def arq_run(self, how="ok", result="ok", code=0, **station):
        a, b = pair()
        for k, v in station.items():
            setattr(b, k, v)
        arq = FakeArq([a, b], how=how, result=result, code=code)
        rc, lines = run(a, b, arq=arq)
        # 6c's lines (and every MEASURED line, which the end key after it has none of)
        return rc, [x for x in lines if "by ARQ" in x or "TEST DROP" in x or x.startswith("MEASURED")], a, b, arq

    def test_6c_a_turnaround_over_the_ack_wait_fails_and_one_from_before_the_link_is_not_read(self):
        """Issue #91: a turnaround whose key ended on this link and came past the ACK wait fails; one whose key ended
        before this link (a pairing across the link's end) is not this link's, and neither gates nor is measured."""
        class Late(FakeArq):
            def result(self, cap_s=ale_leg.LEG_SEND_CAP_S):
                base = ale_leg.now()
                out = super().result(cap_s)
                b = {s.station: s for s in self.stations}[self.receiver].arq
                b["turnarounds"] += [{"at": ale_leg.utc(base + 20), "ms": 63099, "key_end_at": ale_leg.utc(base - 43)},
                                     {"at": ale_leg.utc(base + 25), "ms": 9400, "key_end_at": ale_leg.utc(base + 15)}]
                return out
        a, b = pair()
        rc, lines = run(a, b, arq=Late([a, b]))
        self.assertEqual(rc, 1)
        self.assertIn("FAIL har: the message by ARQ: every turnaround on this link inside the ACK wait (9000 ms): 2 "
                      "measured, 1 over it: [9400] ms", lines)
        self.assertIn("PASS gangleri: the message by ARQ: every turnaround on this link inside the ACK wait (9000 ms): 2 "
                      "measured", lines)
        self.assertFalse(any("63099" in x for x in lines), "the pairing from before the link is not this link's")

    def test_arq_keys_against_the_link_s_end(self):
        """Issue #95: from status.arq, each key's start (key_at, else its end less its air time) against the first ALE
        end stamped from the link up on (ale_ends). A key starting after it is late; one before it, keying across it,
        is not. Keys and ends from before the link up are not this link's."""
        t0, u = KEEP_T0, ale_leg.utc
        st = {"ale_ends": [{"at": u(t0 - 50), "to": "X"}, {"at": u(t0 + 40), "to": "X"}],
              "tx": [{"result": "sent", "key_at": u(t0 - 60)},                       # the link before
                     {"result": "sent", "key_at": u(t0 + 10)},
                     {"result": "sent", "key_at": u(t0 + 38), "link_end_at": u(t0 + 40)},  # keying across the end
                     {"result": "sent", "done_at": u(t0 + 30), "air_s": 2.0},          # no key_at: end less air time
                     {"result": "refused", "at": u(t0 + 45)},
                     {"result": "cancelled", "at": u(t0 + 39), "cancelled_at": u(t0 + 40)}]}
        end, keys, late, cancelled = ale_leg.arq_late_keys(st, t0)
        self.assertEqual((end, len(keys), late, len(cancelled)), (t0 + 40, 3, [], 1))
        st["tx"].append({"result": "sent", "key_at": u(t0 + 41.5)})
        end, keys, late, cancelled = ale_leg.arq_late_keys(st, t0)
        self.assertEqual([round(k - t0, 1) for k, _ in late], [41.5])
        self.assertEqual(ale_leg.arq_late_keys({"tx": [{"result": "sent", "key_at": u(t0 + 5)}]}, t0)[0], None)

    def test_6c_an_arq_key_after_the_link_s_end_fails(self):
        """Issue #95: an ARQ frame held by the PTT owner keyed 1.4 s after Twa ended the link (Har, 2026-12-02). 6c
        reads each station's keys against its own link end, and fails on any that started after it."""
        class LateKey(FakeArq):
            def result(self, cap_s=ale_leg.LEG_SEND_CAP_S):
                base = ale_leg.now()
                out = super().result(cap_s)
                st = {s.station: s for s in self.stations}
                # r is pressed at base + 60 (the fake's clock after the run), and each controller stamps its end then
                for name in (self.sender, self.receiver):
                    st[name].arq["tx"].append({"at": ale_leg.utc(base + 20), "result": "sent",
                                               "key_at": ale_leg.utc(base + 30), "frames": []})
                st[self.receiver].arq["tx"].append({"at": ale_leg.utc(base + 58), "result": "sent",
                                                    "key_at": ale_leg.utc(base + 61.4), "frames": data(0)})
                st[self.sender].arq["tx"].append({"at": ale_leg.utc(base + 59), "result": "cancelled",
                                                  "cancelled_at": ale_leg.utc(base + 60), "frames": data(1)})
                return out
        a, b = pair()
        rc, lines = run(a, b, arq=LateKey([a, b]))
        self.assertEqual(rc, 1)
        self.assertTrue(any(x.startswith("FAIL har: the message by ARQ: no ARQ key started after the link's end: 1 did, "
                                         "1.4 s after it") for x in lines), [x for x in lines if "link's end" in x])
        self.assertTrue(any(x.startswith("PASS gangleri: the message by ARQ: no ARQ key started after the link's end")
                            and "1 frame cancelled at the end" in x for x in lines),
                        [x for x in lines if "link's end" in x])

    def test_a_refusal_after_r_fails_before_the_next_call(self):
        """Issue #90: status.arq.refused growing between an r and the next call fails, at 6c's start for 6b's r and at
        the end key's for 6c's."""
        a, b = pair()
        b.arq["refused"].append({"at": ale_leg.utc(KEEP_T0 + 500), "why": "no ALE link is up in svc: an ARQ frame goes "
                                 "only on a link", "frames": ["PHYSICAL LINK BREAK"]})
        rc, lines = run(a, b)
        self.assertEqual(rc, 1)
        self.assertIn("PASS gangleri: the message by ARQ: nothing refused after the r before it, up to this call", lines)
        self.assertTrue(any(x.startswith("FAIL har: the message by ARQ: nothing refused after the r before it, up to this "
                                         "call: 1, [(['PHYSICAL LINK BREAK'], ") for x in lines), lines)
        self.assertTrue(any(x.startswith("FAIL har: the end key: nothing refused after the r before it") for x in lines))

    def test_6c_nothing_dropped_fails_the_drop_the_resend_and_the_second_try(self):
        rc, lines, a, b, _ = self.arq_run("no-drop")
        self.assertEqual(rc, 1)
        self.assertEqual([x for x in lines if x.startswith("FAIL")], [
            "FAIL har: the message by ARQ: the test drop took 0 data frame(s) (it must take one, the message's 3rd, "
            "sequence 2)",
            "FAIL gangleri: the message by ARQ: its node resent the dropped frame: nothing was dropped to resend",
            "FAIL har: the message by ARQ: the dropped frame taken on the second try (heard: never)"])
        self.assertEqual(lines[-1], DROP_CLEARED)

    def test_6c_a_drop_never_resent_fails_and_the_message_is_not_whole(self):
        rc, lines, *_ = self.arq_run("no-resend")
        self.assertEqual(rc, 1)
        self.assertIn("FAIL gangleri: the message by ARQ: its node resent the dropped frame: no resend of sequence 2 in "
                      "status.arq.resent", lines)
        self.assertIn("FAIL har: the message by ARQ: the dropped frame taken on the second try (heard: ['dropped: the test "
                      "drop (arq-test-drop)'])", lines)
        self.assertIn("FAIL har: the message by ARQ: every data frame reached its node (sent [0, 1, 2, 3], taken in the "
                      "order [0, 1, 3])", lines)

    def test_6c_a_message_under_3_data_frames_fails(self):
        rc, lines, *_ = self.arq_run("short")
        self.assertEqual(rc, 1)
        self.assertIn("FAIL gangleri: the message by ARQ: 2 data frames keyed (at least 3)", lines)

    def test_6c_no_confirm_from_the_node_fails(self):
        rc, lines, *_ = self.arq_run("unconfirmed")
        self.assertEqual(rc, 1)
        self.assertIn("FAIL gangleri: the message by ARQ: its node confirmed the transfer to the next hop (the far station's receipt proves delivery): "
                      "not delivered", lines)
        self.assertIn("MEASURED gangleri: confirm latency, submitted to the node's confirm: none confirmed", lines)

    def test_6c_a_walk_step_that_fails_is_its_line_and_the_gate_and_r_still_run(self):
        rc, lines, a, b, arq = self.arq_run(result="A's MSG-VIEW: ARQ confirmed the link transfer", code=1)
        self.assertEqual(rc, 1)
        self.assertIn('FAIL gangleri: the message by ARQ: A\'s MSG-VIEW: ARQ confirmed the link transfer: TESTGC: MSG-VIEW\'s EVENTS on '
                      'TESTGC-9 shows "5066 ARQ confirmed the link transfer": observation timeout after 60000 ms (runner '
                      'policy, not protocol); last request state: sent', lines)  # the node confirmed it: a silent screen fails
        self.assertTrue(any(x.startswith("PASS gangleri: the message by ARQ: ended with r: ") for x in lines), lines)
        self.assertIn("PASS gangleri: the message by ARQ: its node resent the dropped frame (sequence 2, 16.2 s after the "
                      "first)", lines)
        self.assertEqual(arq.events, ["prepare", "start", "go", "result", "close"])

    def test_6c_a_refused_drop_places_no_call_and_is_still_cleared(self):
        rc, lines, a, b, arq = self.arq_run(drop_ok=False)
        self.assertEqual(rc, 1)
        self.assertIn("FAIL har: the message by ARQ: its test drop set to data3 (arq_test_drop: arq_test_drop: refused; "
                      "status.arq.test_drop reads none)", lines)
        self.assertFalse(any("the message by ARQ: the call" in x for x in lines), "no call without the drop")
        self.assertEqual(len(a.placed_on), 3, "the first call, 6b's and the end key's: none for 6c")
        self.assertEqual(arq.events, ["prepare", "start", "stop", "close"])
        self.assertEqual(b.drops_set, ["data3", ""], "cleared all the same")

    def test_6c_a_drop_left_set_fails_loudly(self):
        rc, lines, a, b, _ = self.arq_run(drop_sticks=True)
        self.assertEqual(rc, 1)
        self.assertEqual(lines[-2:], [
            "FAIL har: the message by ARQ: its test drop cleared (arq_test_drop: ok; status.arq.test_drop reads data3)",
            "FAIL har: ITS TEST DROP MAY STILL BE SET: restart its gale-rx, or send arq_test_drop with an empty spec; T2 "
            "fails while it is"])

    def test_reply_windows_grant_both_stations_before_calling_from_answers_off(self):
        g, h = pair(on=False)
        g.on = False
        with patch.object(ale_leg, "LinkSend"), patch.object(ale_leg, "after_grant", return_value=1) as first_call:
            ale_leg.leg("har", "gangleri", {"gangleri": g, "har": h}, ADDR, on_kiosk=kiosk,
                        out=lambda *_: None, reply_windows=True, sis_delivery=True)
        first_call.assert_called_once()
        self.assertTrue(g.on, "Gangleri must answer the first call")
        self.assertTrue(h.on, "Har must answer the reverse ARQ call")

    def test_reply_windows_run_the_reverse_leg_with_the_receipt_and_its_gate(self):
        """--reply-windows: after the leg, the called station calls back and the same ARQ walk runs the other way,
        its receipt and all (no data-only runner), with the reply windows of the message's data and the receipt's."""
        made, linked = [], []

        class Runner(FakeArq):
            def __init__(self, ios, sender, receiver, addrs, rundir, **kw):
                made.append((sender, receiver, sorted(kw.items())))
                self.rundir = rundir
                super().__init__(list(ios.values()), sender=sender, receiver=receiver)

        saved = {n: getattr(ale_leg, n) for n in ("after_grant", "arq_link", "LinkSend")}
        ale_leg.after_grant = lambda *a, **k: 0
        ale_leg.arq_link = lambda caller, called, ios, addrs, pick, on_kiosk, out, arq, reply_windows=False: \
            linked.append((caller, called, arq.sender, reply_windows)) or 0
        ale_leg.LinkSend = Runner
        tmp = tempfile.mkdtemp(dir=os.environ.get("TMPDIR") or None)
        try:
            a, b = pair()
            arq = FakeArq([a, b])
            arq.rundir = os.path.join(tmp, "traffic-arq")
            ale_leg.REFUSED_AFTER_R.clear()
            rc = with_clock(Clock(), lambda: ale_leg.leg("gangleri", "har", {"gangleri": a, "har": b}, ADDR,
                                                         on_kiosk=kiosk, out=lambda *_: None, traffic=FakeTraffic([a, b]),
                                                         keep=FakeTraffic([a, b], clock=Clock()), arq=arq,
                                                         reply_windows=True))
        finally:
            for n, f in saved.items():
                setattr(ale_leg, n, f)
            shutil.rmtree(tmp, ignore_errors=True)
        self.assertEqual(rc, 0)
        self.assertEqual(made, [("har", "gangleri", [("arq", True), ("sis_delivery", False)])],
                         "the reverse runner: har sends, no data-only")
        self.assertEqual(linked, [("har", "gangleri", "har", True)])

    def test_reply_windows_both_legs_pass_the_receipt_and_time_both_exchanges(self):
        """The whole walk with --reply-windows: each leg's ARQ walk runs to A's outbox showing the receipt, each gate
        reads the receipt back by ARQ, and the 5066 reply windows are read for the message's data and the receipt's."""
        timed = []

        class Runner(FakeArq):
            """LinkSend's stand-in for the reverse leg; a data-only runner would skip the receipt as roundtrip.ts
            arqTrip does (arqDataOnly)."""

            def __init__(self, ios, sender, receiver, addrs, rundir, data_only=False, **kw):
                self.rundir, self.data_only = rundir, data_only
                super().__init__(list(ios.values()), sender=sender, receiver=receiver)
                if data_only:
                    self.res["steps"] = [x for x in self.res["steps"] if "receipt" not in x["name"]]

        a, b = pair()
        who = {id(a.arq): "gangleri", id(b.arq): "har"}
        saved = {n: getattr(ale_leg, n) for n in ("read_ale_reply_window", "arq_reply_windows", "LinkSend")}
        ale_leg.read_ale_reply_window = lambda *a_, **k: 0
        ale_leg.arq_reply_windows = lambda s, r, since: timed.append((who[id(s)], who[id(r)])) or (True, ["timed"])
        ale_leg.LinkSend = Runner
        tmp = tempfile.mkdtemp(dir=os.environ.get("TMPDIR") or None)
        try:
            arq = FakeArq([a, b])
            arq.rundir = os.path.join(tmp, "traffic-arq")
            lines = []
            clock = Clock()
            ale_leg.REFUSED_AFTER_R.clear()
            with_clock(clock, lambda: ale_leg.leg("gangleri", "har", {"gangleri": a, "har": b}, ADDR, on_kiosk=kiosk,
                                                  out=lines.append, traffic=FakeTraffic([a, b]),
                                                  keep=FakeTraffic([a, b], clock=clock), arq=arq, reply_windows=True))
        finally:
            for n, f in saved.items():
                setattr(ale_leg, n, f)
            shutil.rmtree(tmp, ignore_errors=True)
        self.assertEqual(timed, [("gangleri", "har"), ("har", "gangleri"), ("har", "gangleri"), ("gangleri", "har")],
                         "each leg times the message's data, then the receipt's")
        for caller, called in (("gangleri", "har"), ("har", "gangleri")):
            self.assertIn(f"PASS {called}: the message by ARQ: B sends the receipt", lines)
            self.assertIn(f"PASS {caller}: the message by ARQ: A's outbox shows the receipt", lines)
            self.assertIn(f"PASS {called}: the message by ARQ: the receipt went back by ARQ and was confirmed delivered: "
                          f"delivered", lines)

    def test_the_gate_always_asks_for_the_receipt_back_by_arq(self):
        """Both directions of choice 6 hold the called station's receipt to the same gate: its request delivered."""
        a, b = pair()
        arq = FakeArq([a, b], how="ok")
        before = {"gangleri": ale_leg.arq_mark(a.arq), "har": ale_leg.arq_mark(b.arq)}
        with_clock(Clock(), lambda: arq.result())
        b.arq["requests"] = [r for r in b.arq["requests"] if r.get("kind") != "operator"]
        lines = []
        rc = ale_leg.arq_gate("gangleri", "har", before, {"gangleri": a.arq, "har": b.arq}, lines.append)
        self.assertEqual(rc, 1)
        self.assertEqual(lines[-1], "FAIL har: the message by ARQ: the receipt went back by ARQ and was confirmed "
                                    "delivered: no request")

    def test_6c_a_node_not_on_the_radio_fails_and_the_case_still_runs(self):
        a, b = pair()
        b.arq["air"] = None
        b.arq["why"] = "s5066-air names none"
        rc, lines = run(a, b)
        self.assertEqual(rc, 1)
        self.assertIn("FAIL har: the message by ARQ: both stations run their 5066 node on the radio: gangleri: node ready, "
                      "air radio ready; har: node ready, air none not ready (s5066-air names none)", lines)
        self.assertTrue(any(x.startswith("PASS gangleri: the message by ARQ: the call: ") for x in lines), lines)

    # ---- 6b: the link past the old bound (Alex, 2026-12-01: a link ends only on Twa, the end key or the peer's TWAS)
    def release_with_pending_receipt(self, confirm):
        a, b = pair()
        clock = Clock()
        keep = FakeTraffic([a, b], clock=clock)
        request = {"submitted_at": ale_leg.utc(clock.t + 100), "kind": "automatic", "state": "with the node"}
        b.arq["requests"].append(request)
        elapsed = 0

        def advance(seconds):
            nonlocal elapsed
            self.assertEqual(keep.events[-1], "done")
            self.assertEqual(a.calls[0][2], "linked")
            elapsed += seconds
            if confirm:
                request["state"] = "delivered"

        with patch.object(ale_leg, "time", wraps=ale_leg.time, monotonic=lambda: elapsed, sleep=advance):
            rc, lines = run(a, b, keep=keep)
        self.assertTrue(any("the link past the old bound: ended with r" in line for line in lines))
        return rc, lines, elapsed

    def test_r_waits_for_the_called_stations_receipt_confirmation(self):
        rc, lines, elapsed = self.release_with_pending_receipt(True)
        self.assertEqual(rc, 0, lines)
        self.assertEqual(elapsed, .25)

    def test_r_still_ends_the_link_after_the_unconfirmed_receipt_timeout(self):
        rc, lines, elapsed = self.release_with_pending_receipt(False)
        self.assertEqual(rc, 1, lines)
        self.assertEqual(elapsed, ale_leg.ARQ_RELEASE_WAIT_S)
        self.assertTrue(any(line.startswith("FAIL") and "har automatic request (with the node)" in line
                            for line in lines), lines)

    def test_r_waits_for_an_active_caller_key_but_ignores_previous_link_history(self):
        a, b = pair()
        clock = Clock()
        b.arq["requests"].append({"submitted_at": ale_leg.utc(clock.t - 1), "kind": "operator",
                                  "state": "with the node"})
        tx = {"at": ale_leg.utc(clock.t + 100), "result": "taken", "frames": [{"type": "ACK-ONLY"}]}
        a.arq["tx"].append(tx)

        def finish_key(seconds):
            clock.t += seconds
            tx["result"] = "sent"

        with patch.object(ale_leg, "time", wraps=ale_leg.time, monotonic=clock, sleep=finish_key):
            rc = ale_leg.wait_arq_release({"a": a, "b": b}, ("a", "b"), clock.t, self.fail)
        self.assertEqual(rc, 0)
        self.assertEqual(tx["result"], "sent")

    def test_a_link_that_twa_ended_under_the_traffic_fails_the_old_bound_and_r_finds_nothing(self):
        a, b = pair()
        keep = FakeTraffic([a, b], clock=Clock())
        real = keep.wait_done

        def wait_done(cap_s):
            out = real(cap_s)
            a.twa_end("self")  # the link ended on Twa while the traffic ran: the traffic did not keep it
            return out
        keep.wait_done = wait_done
        rc, lines = run(a, b, keep=keep)
        self.assertEqual(rc, 1, lines)
        self.assertIn("FAIL gangleri: the link past the old bound: ale_calls reads the call ended: no activity for Twa, "
                      "135 s after BOOK showed it linked (it must read linked past 120 s)", lines)
        self.assertIn("FAIL gangleri: the link past the old bound: BOOK r did not end it: BOOK: no ALE call placed here "
                      "is up: nothing to end", lines)
        self.assertRegex(lines[-3], r"^PASS gangleri: the end key: BOOK: ALE link to TESTHA1: ended ", "r still tested")

    def test_rounds_that_end_before_the_old_bound_fail(self):
        a, b = pair()
        rc, lines = run(a, b, keep=FakeTraffic([a, b], clock=Clock(), lasted=100))
        self.assertEqual(rc, 1, lines)
        self.assertIn("FAIL gangleri: the link past the old bound: ale_calls reads the call linked, 100 s after BOOK "
                      "showed it linked (it must read linked past 120 s)", lines)
        self.assertTrue(any(x.startswith("PASS gangleri: the link past the old bound: ended with r: ") for x in lines))

    def test_a_receipt_that_fails_is_a_fail_line_on_the_called_station_and_the_link_is_still_ended(self):
        a, b = pair()
        rc, lines = run(a, b, keep=FakeTraffic([a, b], clock=Clock(), result="B receipts message 5", code=1))
        self.assertEqual(rc, 1, lines)
        self.assertIn("FAIL har: on the link past the old bound: B receipts message 5: TESTHC: the core has TESTGC-5 in: "
                      "not within 60000 ms", lines)
        self.assertIn("INFO har: on the link past the old bound: receipt step counts for 13 sends, 12 receipted by har (1, 2, 3, 4, 6, 7, 8, "
                      "9, 10, 11, 12, 13), 1 not (5)", lines)
        self.assertFalse(any(" messages sent, one every " in x for x in lines), "no PASS line for traffic that failed")
        self.assertTrue(any(x.startswith("PASS gangleri: the link past the old bound: ended with r: ") for x in lines))

    def test_the_gap_at_each_station_is_its_own_frames_and_those_it_received(self):
        """A receipt A never got (lost on the air) leaves A only its own messages: its longest gap is from one of
        them to the next, 10 s; B's frames are unchanged."""
        res = keep_result("gangleri", "har")
        res["frames"] = [f for f in res["frames"] if not (f["station"] == "A" and not f["own"] and "message 7" in f["what"])]
        g = ale_leg.frame_gaps(res, "A", KEEP_T0, KEEP_T0 + 135)
        self.assertEqual((round(g[0]), g[1], g[2], g[3]), (10, 13, 12, "message 7 went out and message 8 went out"))
        g = ale_leg.frame_gaps(res, "B", KEEP_T0, KEEP_T0 + 135)
        self.assertEqual((round(g[0]), g[1], g[2]), (7, 13, 13))
        self.assertIsNone(ale_leg.frame_gaps({"frames": []}, "A", KEEP_T0, KEEP_T0 + 135))
        lines = []
        self.assertEqual(ale_leg.gap_lines(None, "har", "gangleri", KEEP_T0, KEEP_T0 + 1, lines.append), 1)
        self.assertEqual(lines, [f"FAIL {st}: on the link past the old bound: the air at {st} not measured (its "
                                 f"controller was not read)" for st in ("har", "gangleri")])

    def test_6b_the_gap_is_measured_on_the_air_and_fails_at_twa(self):
        """Issue #92: the longest time with nothing on the air, from each controller's status.arq (its own keys, and
        the bursts it heard, carrier to hand-over), not the core's message states; reaching Twa with the link held
        fails. An ARQ message's 'sent' at its node's confirm is never read as air."""
        t0, u = KEEP_T0, ale_leg.utc
        busy = {"tx": [{"result": "sent", "done_at": u(t0 + 8), "air_s": 2.0},
                       {"result": "refused", "done_at": u(t0 + 20), "air_s": 9.0},
                       {"result": "sent", "done_at": u(t0 + 30), "air_s": 15.0}],
                "bursts": [{"carrier_at": u(t0 + 10), "at": u(t0 + 12.5)}, {"carrier_at": None, "at": u(t0 + 50)}]}
        quiet = {"tx": [{"result": "sent", "done_at": u(t0 + 5), "air_s": 2.0}],
                 "bursts": [{"carrier_at": u(t0 + 40), "at": u(t0 + 42)}]}
        self.assertEqual(ale_leg.air_gap(busy, t0, t0 + 55), (20.0, "its own key and a burst heard", 2, 2))
        self.assertEqual(ale_leg.air_gap(quiet, t0, t0 + 55), (35.0, "its own key and a burst heard", 1, 1))
        self.assertIsNone(ale_leg.air_gap({"tx": [], "bursts": []}, t0, t0 + 55))
        # choice 6b, 2026-12-02: status.arq keeps earlier links' keys and bursts too; the counts are of this window's
        # alone (it read "14 of its own keys and 0 bursts heard" with 8 keys and 6 bursts on the link)
        earlier = {"tx": [{"result": "sent", "done_at": u(t0 - 100 + i), "air_s": 0.5} for i in range(6)] + busy["tx"],
                   "bursts": [{"carrier_at": u(t0 - 90), "at": u(t0 - 89)}] + busy["bursts"]}
        self.assertEqual(ale_leg.air_gap(earlier, t0, t0 + 55), (20.0, "its own key and a burst heard", 2, 2))
        saved = ale_leg.arq_status
        ale_leg.arq_status = lambda io: io
        try:
            lines = []
            rc = ale_leg.gap_lines(None, "gangleri", "har", t0, t0 + 55, lines.append, {"gangleri": busy, "har": quiet})
        finally:
            ale_leg.arq_status = saved
        self.assertEqual(rc, 1)
        self.assertIn("PASS gangleri: on the link past the old bound, the air never went quiet for Twa while the link held "
                      "(20.0 s at most, Twa 30 s)", lines)
        self.assertIn("FAIL har: on the link past the old bound, the air never went quiet for Twa while the link held "
                      "(35.0 s at most, Twa 30 s)", lines)

    def test_6b_the_gap_window_ends_at_the_link_s_end_if_that_comes_before_r(self):
        """Issue #94: the window runs from the link up to its end (the first end stamped in status.arq.ale_ends after
        the link up) or r, whichever comes first: the quiet after Twa has ended the link is not counted. An end stamped
        before the link up (an earlier link's) or after r leaves r as the window's end. The gate stays: 30 s of quiet
        while the link held still fails."""
        t0, u = KEEP_T0, ale_leg.utc
        keys = [{"result": "sent", "done_at": u(t0 + 6), "air_s": 2.0}]
        heard = [{"carrier_at": u(t0 + 10), "at": u(t0 + 12)}]
        ended = {"tx": keys, "bursts": heard, "ale_ends": [{"at": u(t0 - 50), "to": "X"}, {"at": u(t0 + 40), "to": "X"}]}
        self.assertEqual(ale_leg.air_gap(ended, t0, t0 + 100), (28.0, "a burst heard and the link's end", 1, 1))
        late = dict(ended, ale_ends=[{"at": u(t0 + 120), "to": "X"}])
        self.assertEqual(ale_leg.air_gap(late, t0, t0 + 35), (23.0, "a burst heard and r", 1, 1))
        held = dict(ended, ale_ends=[{"at": u(t0 + 50), "to": "X"}])
        self.assertEqual(ale_leg.air_gap(held, t0, t0 + 100), (38.0, "a burst heard and the link's end", 1, 1))
        saved = ale_leg.arq_status
        ale_leg.arq_status = lambda io: io
        try:
            lines = []
            rc = ale_leg.gap_lines(None, "gangleri", "har", t0, t0 + 100, lines.append, {"gangleri": ended, "har": held})
        finally:
            ale_leg.arq_status = saved
        self.assertEqual(rc, 1)
        self.assertIn("PASS gangleri: on the link past the old bound, the air never went quiet for Twa while the link held "
                      "(28.0 s at most, Twa 30 s)", lines)
        self.assertIn("FAIL har: on the link past the old bound, the air never went quiet for Twa while the link held "
                      "(38.0 s at most, Twa 30 s)", lines)
        self.assertTrue(any(x.startswith("MEASURED gangleri: ") and x.endswith("from the link up to its end, before r")
                            for x in lines), lines)

    def test_mapped_live_peer(self):
        a, b = pair()
        for station, peer in ((a, "har"), (b, "gangleri")):
            addr, label = ADDR[peer], CALL[peer]
            station.peer_addresses = {"svc": [addr, label]}
            def mapped(req, api=station.api, label=label):
                result = api(req)
                for link in result.get("linked", []):
                    link["to"] = label
                return result
            station.api = mapped
            def draw(lines, els, original=station.draw, addr=addr, label=label):
                for el in els:
                    if el.get("tid") in ("main-ale-up", "book-ale-link"):
                        el["text"] = el["text"].replace(addr, label)
                return original(lines, els)
            station.draw = draw
        rc, lines = run(a, b)
        self.assertEqual(rc, 0, lines)
        self.assertIn(MAIN_UP[0].replace(ADDR["har"], CALL["har"]), lines)
        self.assertIn(MAIN_UP[1].replace(ADDR["gangleri"], CALL["gangleri"]), lines)

    def test_mapped_live_row_blocks_last_call(self):
        a, _ = pair()
        peer, label = ADDR["har"], CALL["har"]
        a.peer_addresses = {"svc": [peer, label]}
        a.calls = [("", label, "linked", "")]
        up = a.main_link()
        last = W("main-last-call", {"peer": peer, "role": W("main-ale-role.caller"),
                                    "where": W("main-ale-where", {"channel": a.api_channel, "service": "svc"}),
                                    "at": "", "why": ""})
        a.calls = []
        a.main_link = lambda: up + [("main-last-call", last, "main-last-call")]
        with self.assertRaises(aw.DriverError):
            aw.main_link_walk(a, a, "ended", peer, "this station called", 0)
        self.assertFalse(aw.link_peer(a, peer, label, "other"))
        self.assertFalse(aw.link_peer(a, peer, "UNRELATED", "svc"))

    def test_live_row_beside_last_call_needs_no_strip(self):
        a, b = pair()
        rows = a.main_link
        last = W("main-last-call", {"peer": "TESTHA1", "role": W("main-ale-role.caller"),
                                    "where": W("main-ale-where", {"channel": "N1", "service": "svc"}),
                                    "at": "", "why": ""})
        a.main_link = lambda: rows() + [("main-last-call", last, "main-last-call")] if a.calls and not a.ended else rows()
        rc, lines = run(a, b)
        self.assertIn(MAIN_UP[0], lines)
        self.assertEqual(rc, 0, lines)

    def test_ready_book_skips_extra_poll(self):
        a, b = pair()
        b.links = [ADDR["gangleri"]]
        with patch.object(aw, "BOOK_READ_S", 2.5), patch.object(aw.time, "sleep") as sleep:
            self.assertEqual(ale_leg.called_book_read("gangleri", "har", {"har": b}, ADDR, kiosk, lambda _: None), 0)
            self.assertNotIn((2.5,), [c.args for c in sleep.call_args_list])
            b.links = []
            self.assertEqual(ale_leg.called_book_read("gangleri", "har", {"har": b}, ADDR, kiosk, lambda _: None), 1)
            self.assertIn((2.5,), [c.args for c in sleep.call_args_list])

    def test_slow_live_reads_fail_but_release_traffic_inside_twa(self):
        a, b = pair()
        traffic = FakeTraffic([a, b])
        original = ale_leg.main_reads
        def slow(*args):
            if args[4] == "up":
                time.sleep(0.25)
            return original(*args)
        with patch.object(ale_leg, "LINK_READ_S", 0.05, create=True), patch.object(ale_leg, "main_reads", slow):
            rc, lines = run(a, b, traffic)
        self.assertEqual(rc, 1)
        self.assertTrue(any("live link checks timed out" in line for line in lines))
        self.assertIn("go", traffic.events)
        self.assertLess(ale_leg.LINK_READ_S, ale_leg.TWA_S)

    def test_receipt_timeout_does_not_hide_the_live_link(self):
        a, b = pair()
        class Timeout(FakeTraffic):
            def result(self):
                a.twa_end("self")
                return super().result()
        rc, lines = run(a, b, Timeout([a, b], result="B's core has the receipt out", code=1))
        self.assertEqual(rc, 1)
        self.assertTrue(any("FAIL har: on the link: B's core has the receipt out" in s for s in lines))
        for line in MAIN_UP + ["PASS har: BOOK: Linked to TESTGA1 (it called this station) on N1 (svc)"]:
            self.assertIn(line, lines)

    def test_a_twa_end_before_r_is_a_valid_141b_end(self):
        """Alex, 2026-12-01: "a Twa end of an idle link is a valid 141B end": BOOK r finds nothing to end, and the
        caller's ale_calls reads the call ended, "no activity for Twa"."""
        a, b = pair()
        a.twa_first = "self"
        rc, lines = run(a, b)
        self.assertEqual(rc, 0, lines)
        self.assertIn("PASS gangleri: the link ended on Twa before r, a valid 141B end (MIL-STD-188-141B A.5.5.3.5.2): "
                      "BOOK r: BOOK: no ALE call placed here is up: nothing to end; its ale_calls reads the call ended: "
                      "no activity for Twa", lines)
        self.assertIn("PASS gangleri: MAIN: ALE link ended: TESTHA1 (this station called) on N1 (svc) at 15:01:00Z: no "
                      "activity for Twa; ale_calls confirms it (pressed nothing)", lines)
        self.assertRegex(lines[-3], r"^PASS gangleri: the end key: BOOK: ALE link to TESTHA1: ended ", "r still tested")

    def test_a_twa_end_at_the_far_end_whose_twas_ended_the_caller_s_link_is_a_valid_end(self):
        a, b = pair()
        a.twa_first = "peer"
        rc, lines = run(a, b)
        self.assertEqual(rc, 0, lines)
        self.assertIn("PASS gangleri: the link ended on Twa before r, a valid 141B end (MIL-STD-188-141B A.5.5.3.5.2): "
                      "BOOK r: BOOK: no ALE call placed here is up: nothing to end; its ale_calls reads the call ended: "
                      "terminated by peer (TWAS), and har's reads its end of the link: no activity for Twa", lines)

    def test_nothing_to_end_without_a_twa_end_fails_and_every_check_still_runs(self):
        a, b = pair()
        a.twa_first = "self"
        real = a.twa_end
        a.twa_end = lambda whose: (real(whose), setattr(a, "calls", [(p, t, "ended", "released") for p, t, _, _ in a.calls]))
        rc, lines = run(a, b)
        self.assertEqual(rc, 1, lines)
        self.assertIn("FAIL gangleri: ending the link: BOOK: no ALE call placed here is up: nothing to end; its ale_calls "
                      "reads the call ended: released", lines)
        self.assertRegex(lines[-3], r"^PASS gangleri: the end key: BOOK: ALE link to TESTHA1: ended ")
        self.assertEqual(lines[-2:], MAIN_ENDED)

    def test_the_end_key_fails_when_r_ends_nothing_and_main_is_still_read(self):
        a, b = pair()
        n = {"r": 0}
        real = a.do

        def do(req):  # the end key's r finds its link ended (as though r did nothing)
            if req["op"] == "keys" and req["keys"][0] == "r" and a.screen == "BOOK":
                n["r"] += 1
                if n["r"] == 4:  # 1: the first link's, 2: 6b's, 3: 6c's, 4: the end key's
                    a.end(next(t for _, t, s, _ in a.calls if s == "linked"))
                    a.said = ""
            return real(req)
        a.do = do
        rc, lines = run(a, b)
        self.assertEqual(rc, 1, lines)
        self.assertEqual(lines[-3], "FAIL gangleri: the end key: BOOK r did not end its link: BOOK: no ALE call "
                                    "placed here is up: nothing to end")
        self.assertEqual(lines[-2:], MAIN_ENDED)

    def test_a_round_trip_step_that_fails_is_a_fail_line_and_every_check_still_runs(self):
        a, b = pair()
        rc, lines = run(a, b, FakeTraffic([a, b], result="B's inbox shows it", code=1))
        self.assertEqual(rc, 1, lines)
        self.assertIn("FAIL har: on the link: B's inbox shows it: TESTHC: the core has TESTGC-7 in: not within 60000 ms", lines)
        self.assertNotIn("PASS har: on the link: B opens it (MSG-VIEW)", lines)
        self.assertEqual(lines[-11:-9], MAIN_ENDED)  # then 6c's link-end gate (issue #95), then the drop cleared
        self.assertEqual(lines[-7], DROP_CLEARED)
        self.assertRegex(lines[-3], r"^PASS gangleri: the end key: BOOK: ALE link to TESTHA1: ended ")

    def test_a_round_trip_with_no_result_or_a_bad_exit_fails(self):
        a, b = pair()
        rc, lines = run(a, b, FakeTraffic([a, b], result=None, code=1))
        self.assertEqual(rc, 1, lines)
        self.assertIn("FAIL gangleri: the message on the link: the round trip gave no result (exit 1; log: "
                      "/x/playwright-leg-send.log)", lines)
        a, b = pair()
        rc, lines = run(a, b, FakeTraffic([a, b], code=None))
        self.assertEqual(rc, 1, lines)
        self.assertIn("FAIL gangleri: the message on the link: every step passed, and the run exited late (log: "
                      "/x/playwright-leg-send.log)", lines)

    def test_a_traffic_runner_that_cannot_start_fails_and_the_call_and_every_check_still_run(self):
        a, b = pair()
        t = FakeTraffic([a, b], prepare_why="gale-web has no node_modules, and npm ci exited 1 (log: /x/npm-ci.log)")
        rc, lines = run(a, b, t)
        self.assertEqual(rc, 1, lines)
        self.assertEqual(t.events, ["prepare", "go", "close"], "never started, so no result is waited for")
        self.assertIn("FAIL gangleri: the message on the link: its runner could not start: gale-web has no node_modules, "
                      "and npm ci exited 1 (log: /x/npm-ci.log)", lines)
        self.assertTrue(any(x.startswith("PASS gangleri: BOOK: ALE call to TESTHA1") for x in lines), lines)
        self.assertEqual(lines[-2:], MAIN_ENDED)

    def test_a_reply_that_started_after_twr_fails_and_the_link_is_still_ended(self):
        a, b = pair()
        a.reply = 1304.0  # inside Twr as shown; with the 4 ms it can read early, over it
        rc, lines = run(a, b)
        self.assertEqual(rc, 1, lines)
        self.assertEqual(lines[4], "FAIL gangleri: BOOK: the reply started 1304.0 ms after the call; with the 4.0 ms it can "
                                   "read early, as late as 1308.0 ms, over Twr 1306.7 ms by 1.3 ms; not counted: the receive "
                                   "path, the call's player start-up")
        self.assertIn("PASS har: BOOK: Linked to TESTGA1 (it called this station) on N1 (svc)", lines)
        self.assertIn("PASS gangleri: BOOK: ALE link to TESTHA1: ended (pressed F8 F10 x b r y F10 F8)", lines)
        self.assertEqual(lines[-2:], MAIN_ENDED)
        self.assertEqual(b.links, [], "the link ended")

    def test_measured_late_terms_come_off_the_start_and_are_printed(self):
        """Over Twr as shown, within it once the late terms the line shows measured come off (docs/ale-link.md, "The
        reply's start"); each is a MEASURED line. Har's BOOK with no answer timing says so, and the leg still passes."""
        a, b = pair()
        a.reply = 1353.4
        a.measured = ("; measured late: the call's player start-up to its sound card's start 45.2 ms, the receive path "
                      "from its capture to ale-link 12.3 ms")
        b.answer_text = ""
        rc, lines = run(a, b)
        self.assertEqual(rc, 0, lines)
        self.assertEqual(lines[4], "PASS gangleri: BOOK: the reply started 1353.4 ms after the call; less the measured "
                                   "late terms (the call's player start-up 45.2 ms, the receive path 12.3 ms), 1295.9 ms; "
                                   "with the 4.0 ms it can read early, by 1299.9 ms at the latest, within Twr 1306.7 ms "
                                   "(6.8 ms to spare); not counted: the receive path, the call's player start-up")
        self.assertEqual(lines[5:7], ["MEASURED gangleri: BOOK: the call's player start-up, late by 45.2 ms (taken off the reply start)",
                                      "MEASURED gangleri: BOOK: the receive path, late by 12.3 ms (taken off the reply start)"])
        self.assertIn("MEASURED har: BOOK: the answer's timing: not shown on BOOK (the station controller gave none)", lines)
        # A term not measured is never taken off: the same start with only one term measured is over Twr.
        a, b = pair()
        a.reply = 1353.4
        a.measured = "; measured late: the call's player start-up to its sound card's start 45.2 ms"
        rc, lines = run(a, b)
        self.assertEqual(rc, 1, lines)
        self.assertTrue(lines[4].startswith("FAIL gangleri: BOOK: the reply started 1353.4 ms after the call; less the "
                                            "measured late terms (the call's player start-up 45.2 ms), 1308.2 ms;"), lines[4])

    def test_a_start_that_may_read_early_without_bound_is_unproven_and_fails(self):
        a, b = pair()
        a.early = None
        rc, lines = run(a, b)
        self.assertEqual(rc, 1, lines)
        self.assertTrue(lines[4].startswith("FAIL gangleri: BOOK: unproven: the reply started 1043.5 ms after the call, "
                                            "and it may read early by an amount not bounded"), lines[4])
        self.assertIn("PASS gangleri: BOOK: ALE link to TESTHA1: ended (pressed F8 F10 x b r y F10 F8)", lines)

    def test_a_linked_call_with_no_reply_start_on_the_screen_fails_naming_what_is_missing(self):
        a, b = pair()
        a.reply = None
        rc, lines = run(a, b)
        self.assertEqual(rc, 1, lines)
        self.assertEqual(lines[4], f"FAIL gangleri: BOOK: the call line shows no reply start ({NO_REPLY_START}), so the "
                                   f"reply window (Twr) is not proven")
        self.assertIn("PASS gangleri: BOOK: ALE link to TESTHA1: ended (pressed F8 F10 x b r y F10 F8)", lines)

    def test_a_reply_start_ale_calls_does_not_confirm_fails(self):
        a, b = pair()
        a.api_reply = 900.0
        rc, lines = run(a, b)
        self.assertEqual(rc, 1, lines)
        self.assertEqual(lines[4], "FAIL gangleri: BOOK: BOOK shows the reply start 1043.5 ms, and ale_calls reads 900.0")
        self.assertIn("PASS gangleri: BOOK: ALE link to TESTHA1: ended (pressed F8 F10 x b r y F10 F8)", lines,
                      "the link is still ended")

    def test_a_main_that_shows_no_link_line_fails_and_the_link_is_still_ended(self):
        """MAIN must alert the operator at both ends (MIL-STD-188-141B A.5.5.3.4): a kiosk whose MAIN draws no link
        line fails, naming what MAIN showed; the leg still ends the link from the caller's BOOK."""
        a, b = pair()
        b.main_shows = False
        rc, lines = run(a, b)
        self.assertEqual(rc, 1, lines)
        up = lines.index(MAIN_UP[0])
        self.assertEqual(lines[up + 1], "FAIL har: MAIN: no \"ALE link up: TESTGA1 (it called this station)\" line within "
                                        f"{aw.MAIN_LINK_S} s; MAIN shows no ALE link line")
        self.assertIn("PASS gangleri: BOOK: ALE link to TESTHA1: ended (pressed F8 F10 x b r y F10 F8)", lines)
        self.assertEqual(lines[-2], MAIN_ENDED[0])
        self.assertTrue(lines[-1].startswith('FAIL har: MAIN: no "ALE link ended: TESTGA1 (it called this station)" line'), lines[-1])
        self.assertEqual(b.links, [], "the link ended")

    def test_a_main_line_ale_calls_does_not_confirm_fails(self):
        a, b = pair()
        a.api_channel = "N2"
        rc, lines = run(a, b)
        self.assertEqual(rc, 1, lines)
        up = at(lines, r"^FAIL gangleri: MAIN: ALE link up: ")
        self.assertEqual(lines[up], "FAIL gangleri: MAIN: ALE link up: TESTHA1 (this station called) on N1 (svc) since 15:00:10Z; "
                                    "MAIN shows the link up on N1 (svc), and ale_calls' links read "
                                    "[{'to': 'TESTHA1', 'role': 'caller', 'service': 'svc', 'channel': 'N2', 'since': '2099-12-31T15:00:10Z'}] "
                                    "(pressed nothing)")
        self.assertEqual(lines[up + 1], MAIN_UP[1])
        self.assertTrue(lines[-2].startswith("FAIL gangleri: MAIN: ALE link ended: TESTHA1 (this station called) on N1 (svc) "
                                             "at 15:01:00Z: released; MAIN shows the link ended on N1 (svc), and ale_calls reads "
                                             "('ended', 'N2', 'svc')"), lines[-2])
        self.assertEqual(lines[-1], MAIN_ENDED[1])

    def test_a_grant_refused_at_the_y_fails_with_the_screen_s_why_and_no_call_is_placed(self):
        a, b = pair()
        b.grant = lambda: setattr(b, "said", f"{ALE_ROW_LABEL}: not done: the station controller: {NO_GRANT}")
        t = FakeTraffic([a, b])
        rc, lines = run(a, b, t)
        self.assertEqual(rc, 1, lines)
        self.assertEqual(lines[-1], f"FAIL har: STEPS: {ALE_ROW_LABEL}: not done: the station controller: {NO_GRANT}")
        self.assertEqual(a.calls, [], "no call is placed without the grant")
        self.assertNotIn("l", a.pressed)
        self.assertEqual(t.events, [])

    def test_a_call_that_fails_is_a_failure_with_the_screen_s_why(self):
        a, b = pair(on=True)
        b.mute = True
        rc, lines = run(a, b)
        self.assertEqual(rc, 1, lines)
        self.assertEqual(lines[3], "FAIL gangleri: BOOK: ALE call to TESTHA1 (placed 15:00:01Z): failed: no response")
        self.assertIn("FAIL gangleri: the link past the old bound: the call: BOOK: ALE call to TESTHA1 (placed 15:00:02Z): "
                      "failed: no response", lines)
        self.assertIn("FAIL gangleri: the message by ARQ: the call: BOOK: ALE call to TESTHA1 (placed 15:00:03Z): failed: "
                      "no response", lines)
        self.assertEqual(lines[-1], "FAIL gangleri: the end key: its call: BOOK: ALE call to TESTHA1 (placed "
                                    "15:00:04Z): failed: no response")
        self.assertEqual(b.answers, [f"ALE call from TESTGA1: not answered: {NO_GRANT}"] * 4)

    def test_granted_already_is_not_walked_again(self):
        a, b = pair(on=True)
        rc, lines = run(a, b)
        self.assertEqual(rc, 0, lines)
        self.assertEqual(b.pressed[:5], READ_KEYS)
        self.assertNotIn("p", b.pressed)
        self.assertIn("PASS har: ALE answers already ON (--fresh); steps confirms it", lines)

    def test_not_applicable_on_either_station_is_not_run_from_the_screen_and_nothing_is_granted(self):
        for ga, ha in ((False, True), (True, False)):
            a = Station("gangleri", applies=ga, why=NO_LINK, on=True)
            b = Station("har", applies=ha, why=DRAWS)
            a.peer, b.peer = b, a
            rc, lines = run(a, b)
            st, why = ("gangleri", NO_LINK) if not ga else ("har", DRAWS)
            self.assertEqual(rc, ale_leg.EXIT_NOT_RUN, lines)
            self.assertEqual(lines[-1], f"not run: {st}: {why}")
            self.assertFalse({"y", "l", "Enter"} & set(a.pressed + b.pressed))

    def test_today_s_stations_both_read_not_run(self):
        a, b = Station("gangleri", applies=False, why=NO_LINK), Station("har", applies=False, why=DRAWS)
        rc, lines = run(a, b)
        self.assertEqual(rc, ale_leg.EXIT_NOT_RUN)
        self.assertEqual(lines, [f"not run: gangleri: {NO_LINK}", f"not run: har: {DRAWS}"])
        self.assertEqual((a.pressed, b.pressed), (READ_KEYS, READ_KEYS))

    def test_no_ale_line_while_the_row_applies_fails(self):
        a, b = pair()
        b.text = lambda: b.draw([], [])   # a SETTINGS that never shows the line
        rc, lines = run(a, b)
        self.assertEqual(rc, 1)
        self.assertIn("FAIL har: SETTINGS: har: SETTINGS shows no ALE answers line, and steps reads the ALE ANSWER row "
                      "as applying", lines[-1])

    def test_a_failed_step_writes_the_screen_it_last_read_masked_and_names_the_file(self):
        """Choice 6, 2026-12-01: "SETTINGS shows no ALE answers line" with nothing to show what SETTINGS did show. The
        screen the walk read when the step failed goes to the station's run dir, masked, and the FAIL line names it."""
        a, b = pair()
        d = tempfile.mkdtemp(dir=os.environ.get("TMPDIR") or None)
        self.addCleanup(shutil.rmtree, d, True)
        b.logdir = d
        aw.learn_values([ADDR["har"]])
        self.addCleanup(aw.forget_learned)
        b.text = lambda: b.draw([f"This station: {ADDR['har']}"], [])   # SETTINGS with no ALE line
        rc, lines = run(a, b)
        self.assertEqual(rc, 1)
        path = os.path.join(d, "screen-settings.txt")
        self.assertTrue(lines[-1].startswith("FAIL har: SETTINGS: har: SETTINGS shows no ALE answers line"), lines[-1])
        self.assertTrue(lines[-1].endswith(f" (screen: {path})"), lines[-1])
        with open(path) as fh:
            shot = fh.read()
        self.assertIn("SETTINGS\n", shot, "the screen as the failed step left it, not home")
        self.assertNotIn(ADDR["har"], shot)
        self.assertEqual((b.screen, b.layer), ("MAIN", "Operate"), "the kiosk is still left home")

    def test_a_failure_with_no_run_dir_names_no_file(self):
        a, b = pair()
        b.text = lambda: b.draw([], [])
        rc, lines = run(a, b)
        self.assertEqual(rc, 1)
        self.assertNotIn("(screen:", lines[-1])
        e = aw.DriverError("x")
        self.assertEqual(ale_leg.screen_note(types_ns(logdir=None), "settings", e), "")

    def test_steps_with_no_ale_answer_row_fails_and_grants_nothing(self):
        a, b = pair(steps_row=False)
        rc, lines = run(a, b)
        self.assertEqual(rc, 1)
        self.assertEqual(lines[-1], "FAIL har: STEPS shows no ALE ANSWER row (a gale-web older than the row)")
        self.assertFalse(b.on)

    def test_the_walk_makes_no_direct_api_or_socket_call_for_an_act(self):
        a, b = pair()
        run(a, b)
        # the core: read only, steps and ale_calls alone, and only to confirm what a screen showed
        self.assertEqual(set(a.reqs + b.reqs), {"steps", "ale_calls"})
        # the kiosk: keys in, text out, nothing else
        self.assertEqual(set(a.ops + b.ops), {"peek", "text", "keys"})
        # and no act's call or socket in the leg or its walk's steps
        src = inspect.getsource(ale_leg) + "".join(inspect.getsource(f) for f in (
            aw.ale_answers_walk, aw.ale_steps_walk, aw.ale_call_walk, aw.ale_book_read, aw.ale_end_walk, aw.ale_row,
            aw.ale_calls_read, aw._to_settings, aw._to_book, aw._walk, aw._select_row, aw._answer_y,
            aw.main_link_walk, aw.main_link_confirmed, aw.main_link_check))
        for word in ("step_prepare", "step_confirm", "standing_prepare", "standing_off", "ale_call_prepare",
                     "ale_call_confirm", "ale_call_release", "'claim'", '"claim"', "'release'", '"release"',
                     "control.sock", "CTL_SOCK", "socket.", "Sys(", ".step("):
            self.assertNotIn(word, src, word)
        # The station controller is read (Alex, 2026-12-01: station reads are allowed), and asked one thing: 6c's test
        # drop at the called station, set and cleared (Alex, 2026-12-01: only choice 6 sets it).
        self.assertIn("ctl=True", inspect.getsource(ale_leg.main))
        calls = re.findall(r"line_call\([^)]*\)", inspect.getsource(ale_leg))
        self.assertEqual(calls, ['line_call(io.ctl, {"cmd": "scan_status"})', 'line_call(io.ctl, req)'], calls)
        self.assertEqual(set(a.ctl_cmds + b.ctl_cmds), {"status", "arq_test_drop"})
        self.assertEqual((a.drops_set, b.drops_set), ([], ["data3", ""]))
        self.assertEqual(set(re.findall(r"'cmd': '(\w+)'", inspect.getsource(ale_leg))), {"status", "arq_test_drop"})


# A fake npx (and npm): records its arguments, cwd and the env the leg gave it, then plays roundtrip.spec.ts's "ALE leg"
# test: it waits for the go file, and on "go" writes the round trip's result where save() writes it.
FAKE_NPX = r"""#!/usr/bin/env python3
import json, os, sys, time
keys = ("GALE_A", "GALE_B", "GALE_A_ADDR", "GALE_B_ADDR", "GALE_A_URL", "GALE_B_URL", "GALE_A_API", "GALE_B_API",
        "GALE_A_RELAY", "GALE_B_RELAY", "GALE_RT_OUT", "GALE_RT_JSON", "GALE_RT_LEG_GO", "GALE_RT_LEG_GO_MS",
        "GALE_RT_LEG_KEEP_GO", "GALE_RT_LEG_KEEP_S", "GALE_RT_LEG_KEEP_DONE", "GALE_RT_LEG_KEEP_END",
        "GALE_RT_LEG_ARQ_GO")
with open(os.environ["FAKE_NPX_LOG"], "w") as f:
    json.dump({"argv": sys.argv[1:], "cwd": os.getcwd(),
               "env": {k: os.environ[k] for k in keys if os.environ.get(k) is not None}}, f)
if sys.argv[1:2] == ["ci"]:
    sys.exit(int(os.environ.get("FAKE_NPM_EXIT", "0")))
go = os.environ[os.environ.get("FAKE_GO_VAR", "GALE_RT_LEG_GO")]
end = time.time() + 20
while not os.path.exists(go) and time.time() < end:
    time.sleep(0.05)
word = open(go).read().strip()
print("A is " + os.environ["GALE_A"] + ", the go: " + word, flush=True)
if word == "go":
    out = os.environ["GALE_RT_OUT"]
    os.makedirs(out, exist_ok=True)
    with open(os.path.join(out, os.environ.get("FAKE_RESULT_NAME", "leg-send") + ".json"), "w") as f:
        f.write(os.environ["FAKE_RESULT"])
"""


class FakeIO:
    """A StationIO as LinkSend uses it: open(), its forwarded core port and kiosk relay, its run dir, and the core's
    status read (core-api.json status reply)."""

    def __init__(self, station, logdir):
        self.station, self.logdir, self.port, self.kiosk, self.reqs = station, logdir, None, None, []

    def open(self):
        self.port = {"har": 40111, "gangleri": 40110}[self.station]
        self.kiosk = os.path.join(self.logdir, f"{self.station}-kiosk.sock")

    def api(self, req):
        self.reqs.append(req["cmd"])
        assert req == {"cmd": "status"}, req
        r = {"ok": True, "store_mode": "sqlite", "station": CALL[self.station], "modem": "ms110", "modem_ready": True}
        aw.learn_json(r, "status")
        return r


class SisDelivery(unittest.TestCase):
    """Stage 4 item 5 from the kiosk: an ARQ send ends Delivered on the confirm, a non-ARQ send ends Sent and is never
    shown Delivered, and an ARQ send with the link gone fails (#108). Each is a step of roundtrip.ts arqTrip, and the
    leg (ale_leg.arq_steps require) and T1 (agent_walk._roundtrip_step) fail a walk that did not pass it."""

    NON_ARQ_STEPS = None

    @classmethod
    def setUpClass(cls):
        arq = roundtrip_steps("ARQ_STEPS")
        cls.NON_ARQ_STEPS = [arq[0], arq[1], arq[3], arq[4], ale_leg.SIS_STEP_SENT]

    @staticmethod
    def result(names, failed=()):
        steps = [{"name": n, "ok": n not in failed, "ms": 1000} for n in names]
        return {"ok": not failed, "a": CALL["gangleri"], "b": CALL["har"], "steps": steps}

    def test_the_step_names_are_roundtrip_ts_s_own(self):
        with open(ROUNDTRIP_TS, encoding="utf-8") as fh:
            src = fh.read()
        for name in ("SIS_STEP_DELIVERED", "SIS_STEP_SENT", "SIS_STEP_LINK_GONE"):
            m = re.search(rf"export const {name} = '([^']*)';", src)
            self.assertIsNotNone(m, name)
            self.assertEqual(m.group(1), getattr(ale_leg, name), name)

    def test_the_non_arq_step_checks_the_row_for_delivered_not_only_for_sent(self):
        """(b) is an absence: the core's row and the OUTBOX row are read for any claim of delivery after Sent."""
        with open(ROUNDTRIP_TS, encoding="utf-8") as fh:
            src = fh.read()
        body = src[src.index("[locallySent]: async () => {"):src.index("[linkGone]: async () => {")]
        # Sent, as the row draws it: the sheet's out-state words for SENT (Task 0.4: the round trip reads its words
        # from the sheet, db916883), not a copy of them.
        self.assertIn("expectState(a, id!, 'sent', words('out-state', { word: words('out-state-sent'), state: 'SENT' }))", body)
        self.assertIn("rowState(m) === 'delivered' || m.delivered === true", body)
        self.assertIn("shown.state === 'delivered' || /delivered/i.test(shown.text)", body)
        self.assertIn("NON_ARQ_DWELL_MS", body)

    def test_an_arq_walk_without_its_delivered_step_fails_however_ok_it_says_it_is(self):
        lines = []
        rc = ale_leg.arq_steps(self.result(roundtrip_steps("ARQ_STEPS")), 0, "/x/log", "gangleri", "har", 0,
                               lines.append, require=ale_leg.SIS_STEP_DELIVERED)
        self.assertEqual(rc, 1)
        self.assertEqual(lines[-1], f'FAIL gangleri: the message by ARQ: the walk did not pass its step '
                                    f'"{ale_leg.SIS_STEP_DELIVERED}" (it ran no such step)')

    def test_an_arq_walk_whose_delivered_step_failed_fails(self):
        names = roundtrip_steps("ARQ_STEPS") + [ale_leg.SIS_STEP_DELIVERED]
        lines = []
        rc = ale_leg.arq_steps(self.result(names, failed=(ale_leg.SIS_STEP_DELIVERED,)), 1, "/x/log", "gangleri",
                               "har", 0, lines.append, require=ale_leg.SIS_STEP_DELIVERED)
        self.assertEqual(rc, 1)
        self.assertIn(f"FAIL gangleri: the message by ARQ: {ale_leg.SIS_STEP_DELIVERED}", lines)
        self.assertIn("(it ran it, and it failed)", lines[-1])

    def test_an_arq_walk_that_passed_delivered_passes(self):
        names = roundtrip_steps("ARQ_STEPS") + [ale_leg.SIS_STEP_DELIVERED]
        lines = []
        self.assertEqual(ale_leg.arq_steps(self.result(names), 0, "/x/log", "gangleri", "har", 0, lines.append,
                                           require=ale_leg.SIS_STEP_DELIVERED), 0, lines)

    def test_a_non_arq_walk_that_ran_the_arq_walk_instead_fails(self):
        """A spec that ignored GALE_RT_NON_ARQ sends by ARQ and passes every ARQ step: the non-ARQ check still fails."""
        lines = []
        rc = ale_leg.arq_steps(self.result(roundtrip_steps("ARQ_STEPS")), 0, "/x/log", "gangleri", "har", 0,
                               lines.append, non_arq=True, require=ale_leg.SIS_STEP_SENT)
        self.assertEqual(rc, 1)
        self.assertEqual(lines[-1], f'FAIL gangleri: SIS non-ARQ transmission: the walk did not pass its step '
                                    f'"{ale_leg.SIS_STEP_SENT}" (it ran no such step)')

    def test_a_non_arq_walk_that_showed_delivered_fails(self):
        lines = []
        rc = ale_leg.arq_steps(self.result(self.NON_ARQ_STEPS, failed=(ale_leg.SIS_STEP_SENT,)), 1, "/x/log",
                               "gangleri", "har", 0, lines.append, non_arq=True, require=ale_leg.SIS_STEP_SENT)
        self.assertEqual(rc, 1)
        self.assertIn(f"FAIL gangleri: SIS non-ARQ transmission: {ale_leg.SIS_STEP_SENT}", lines)

    def test_the_whole_leg_with_sis_delivery_fails_without_the_delivered_step(self):
        a, b = pair()
        arq = FakeArq([a, b])
        arq.sis_delivery = True
        rc, lines = run(a, b, arq=arq)
        self.assertEqual(rc, 1)
        self.assertIn(f'FAIL gangleri: the message by ARQ: the walk did not pass its step '
                      f'"{ale_leg.SIS_STEP_DELIVERED}" (it ran no such step)', lines)

    def test_the_whole_leg_with_sis_delivery_passes_with_the_delivered_step(self):
        a, b = pair()
        arq = FakeArq([a, b])
        arq.sis_delivery = True
        arq.res["steps"].append({"name": ale_leg.SIS_STEP_DELIVERED, "ok": True, "ms": 1000})
        rc, lines = run(a, b, arq=arq)
        self.assertEqual(rc, 0, [x for x in lines if x.startswith("FAIL")])
        self.assertIn(f"PASS gangleri: the message by ARQ: {ale_leg.SIS_STEP_DELIVERED}", lines)

    def sis_leg(self, non_arq_steps, miss=None, keys=None):
        """leg() with --reply-windows --sis-delivery, the forward and reverse ARQ walks stubbed to pass: each runner
        made, and the leg's exit code and lines. non_arq_steps: the steps the non-ARQ runs' results carry."""
        made, linked = [], []

        class Runner(FakeArq):
            def __init__(self, ios, sender, receiver, addrs, rundir, **kw):
                made.append((sender, receiver, sorted(kw.items())))
                self.rundir, self.t_go = rundir, 0
                super().__init__(list(ios.values()), sender=sender, receiver=receiver)
                self.non_arq, self.sis_delivery = kw.get("non_arq", False), kw.get("sis_delivery", False)
                if self.non_arq:
                    self.res = SisDelivery.result(non_arq_steps)

            def go(self):
                super().go()
                if self.non_arq and keys is not None:
                    keys[self.sender] += 1
                if self.non_arq and self.sender == miss:
                    self.res = SisDelivery.result(non_arq_steps[:3], failed=("B's inbox shows it",))
                    self.res["steps"][-1]["error"] = "the core has msg in: not within 60000 ms"
                    self.code = 1

            def result(self, cap_s=ale_leg.LEG_SEND_CAP_S):
                if not self.non_arq:
                    return super().result(cap_s)
                self.last = (self.res, self.code, "/x/log")
                return self.last

        saved = {n: getattr(ale_leg, n) for n in ("after_grant", "arq_link", "LinkSend")}
        ale_leg.after_grant = lambda *a_, **k: 0
        ale_leg.arq_link = lambda caller, called, ios, addrs, pick, on_kiosk, out, arq, reply_windows=False: \
            linked.append((caller, called, arq.sis_delivery)) or 0
        ale_leg.LinkSend = Runner
        tmp = tempfile.mkdtemp(dir=os.environ.get("TMPDIR") or None)
        lines = []
        try:
            a, b = pair()
            arq = FakeArq([a, b])
            arq.rundir = os.path.join(tmp, "traffic-arq")
            ale_leg.REFUSED_AFTER_R.clear()
            rc = with_clock(Clock(), lambda: ale_leg.leg("gangleri", "har", {"gangleri": a, "har": b}, ADDR,
                                                         on_kiosk=kiosk, out=lines.append, traffic=FakeTraffic([a, b]),
                                                         keep=FakeTraffic([a, b], clock=Clock()), arq=arq,
                                                         reply_windows=True, sis_delivery=True))
        finally:
            for n, f in saved.items():
                setattr(ale_leg, n, f)
            shutil.rmtree(tmp, ignore_errors=True)
        return rc, lines, made, linked

    def watched_sis(self, miss=None, window=None):
        keys = {"gangleri": 0, "har": 0}
        probe = unittest.mock.Mock()
        probe.mark.side_effect = lambda st: {"key_used": keys[st]}
        probe.window.return_value = window
        with patch.object(ale_leg, "WATCH", lambda a, b: ale_leg.lq.Watch(a, b, probe)):
            rc, lines, _, _ = self.sis_leg(self.NON_ARQ_STEPS, miss, keys)
        return rc, lines, probe

    def test_non_arq_proved_inbox_miss(self):
        for source, target in (("gangleri", "har"), ("har", "gangleri")):
            rc, lines, probe = self.watched_sis(source, {"bursts": [{"burst": 472, "rate": 600, "bytes": 0}]})
            self.assertEqual(rc, 0, lines)
            miss, = [line for line in lines if ale_leg.lq.is_line(line)]
            for word in (f"{source} to {target}", "SIS non-ARQ transmission", "burst 472", "delivered no bytes"):
                self.assertIn(word, miss)
            probe.window.assert_called_once()
            self.assertEqual(probe.window.call_args.args[0], target)
            self.assertFalse(any(line.startswith("FAIL ") for line in lines))
            self.assertIn(f"MEASURED {source}: SIS non-ARQ transmission took 3 s of steps", lines)
            self.assertIn(f"PASS {target}: SIS non-ARQ transmission: {ale_leg.SIS_STEP_SENT}", lines)

    def test_non_arq_unproved_inbox_miss(self):
        for window, reason in ((None, "missing decoder evidence from har"),
                               ({"bursts": [{"bytes": 12}]}, "har delivered 1 burst")):
            rc, lines, _ = self.watched_sis("gangleri", window)
            self.assertEqual(rc, 1, lines)
            self.assertTrue(any(line.startswith("FAIL ") and reason in line for line in lines), lines)
            self.assertFalse(any(ale_leg.lq.is_line(line) for line in lines))
            self.assertIn("MEASURED gangleri: SIS non-ARQ transmission took 3 s of steps", lines)

    def test_non_arq_delivered_skips_judgment(self):
        rc, lines, probe = self.watched_sis()
        self.assertEqual(rc, 0, lines)
        self.assertEqual([c.args[0] for c in probe.mark.call_args_list], ["gangleri", "har", "har", "gangleri"])
        probe.window.assert_not_called()
        self.assertFalse(any(ale_leg.lq.is_line(line) for line in lines))
        for st in ("gangleri", "har"):
            self.assertIn(f"PASS {st}: SIS non-ARQ transmission: {ale_leg.SIS_STEP_SENT}", lines)

    def test_sis_delivery_runs_the_reverse_arq_walk_for_delivery_and_non_arq_both_ways(self):
        rc, lines, made, linked = self.sis_leg(self.NON_ARQ_STEPS)
        self.assertEqual(rc, 0, lines)
        self.assertEqual(linked, [("har", "gangleri", True)], "the reverse ARQ walk asks for Delivered too")
        self.assertEqual(made, [("har", "gangleri", [("arq", True), ("sis_delivery", True)]),
                                ("gangleri", "har", [("arq", True), ("non_arq", True)]),
                                ("har", "gangleri", [("arq", True), ("non_arq", True)])])
        for st in ("gangleri", "har"):
            self.assertIn(f"PASS {st}: SIS non-ARQ transmission: {ale_leg.SIS_STEP_SENT}", lines)

    def test_sis_delivery_fails_a_non_arq_run_that_never_checked_sent(self):
        rc, lines, made, _ = self.sis_leg(roundtrip_steps("ARQ_STEPS"))
        self.assertEqual(rc, 1)
        self.assertIn(f'FAIL gangleri: SIS non-ARQ transmission: the walk did not pass its step '
                      f'"{ale_leg.SIS_STEP_SENT}" (it ran no such step)', lines)
        self.assertEqual(len(made), 2, "the leg stops at the first non-ARQ failure")

    def test_link_send_env_carries_the_intent_and_never_data_only(self):
        tmp = tempfile.mkdtemp(dir=os.environ.get("TMPDIR") or None)
        self.addCleanup(shutil.rmtree, tmp, True)
        self.addCleanup(aw.forget_learned)
        ios = {st: FakeIO(st, os.path.join(tmp, st)) for st in ("gangleri", "har")}
        for io in ios.values():
            os.makedirs(io.logdir)
            io.open()
        cases = ((dict(sis_delivery=True), {"GALE_RT_SIS_DELIVERY": "1"}),
                 (dict(non_arq=True), {"GALE_RT_NON_ARQ": "1"}),
                 ({}, {}))
        for kw, want in cases:
            env = ale_leg.LinkSend(ios, "gangleri", "har", ADDR, os.path.join(tmp, "run"), arq=True, **kw).env()
            got = {k: env[k] for k in ("GALE_RT_SIS_DELIVERY", "GALE_RT_NON_ARQ", "GALE_RT_ARQ_DATA_ONLY") if k in env}
            self.assertEqual(got, want, kw)

    def test_t1_reads_a_step_from_the_walk_s_result_file(self):
        tmp = tempfile.mkdtemp(dir=os.environ.get("TMPDIR") or None)
        self.addCleanup(shutil.rmtree, tmp, True)
        step = ale_leg.SIS_STEP_SENT
        self.assertFalse(aw._roundtrip_step(tmp, ale_leg.LEG_ARQ_RESULT, step), "no result file")
        for names, failed, want in ((self.NON_ARQ_STEPS, (), True), (self.NON_ARQ_STEPS, (step,), False),
                                    (roundtrip_steps("ARQ_STEPS"), (), False)):
            with open(os.path.join(tmp, f"{ale_leg.LEG_ARQ_RESULT}.json"), "w", encoding="utf-8") as fh:
                json.dump(self.result(names, failed), fh)
            self.assertEqual(aw._roundtrip_step(tmp, ale_leg.LEG_ARQ_RESULT, step), want, (names, failed))
        with open(os.path.join(tmp, f"{ale_leg.LEG_ARQ_RESULT}.json"), "w", encoding="utf-8") as fh:
            fh.write("{not json")
        self.assertFalse(aw._roundtrip_step(tmp, ale_leg.LEG_ARQ_RESULT, step))

    def test_t1_requires_each_step_by_name_in_the_reply_windows_stand(self):
        src = inspect.getsource(aw.run_arq_case)
        for name in ("SIS_STEP_LINK_GONE", "SIS_STEP_SENT", "SIS_STEP_DELIVERED"):
            self.assertRegex(src, rf"_roundtrip_step\(d, LEG_ARQ_RESULT, {name}\)", name)


class LinkSendRun(unittest.TestCase):
    """LinkSend, the traffic's runner, as a real process: a fake npx on PATH plays the spec's test."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="leg-send.", dir=os.environ.get("TMPDIR") or None)
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.addCleanup(aw.forget_learned)
        bin_ = os.path.join(self.tmp, "bin")
        os.makedirs(bin_)
        for name in ("npx", "npm"):
            path = os.path.join(bin_, name)
            with open(path, "w") as fh:
                fh.write(FAKE_NPX)
            os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)
        self.web = os.path.join(self.tmp, "web")
        os.makedirs(os.path.join(self.web, "node_modules"))
        self.npx_log = os.path.join(self.tmp, "npx.json")
        env = {"PATH": bin_ + os.pathsep + os.environ.get("PATH", ""), "FAKE_NPX_LOG": self.npx_log,
               "FAKE_RESULT": json.dumps(roundtrip_result("har", "gangleri"))}
        saved = {k: os.environ.get(k) for k in env}
        self.addCleanup(lambda: [os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
                                 for k, v in saved.items()])
        os.environ.update(env)
        run = os.path.join(self.tmp, "local", "ale-leg", "20261201T150000Z")
        self.ios = {st: FakeIO(st, os.path.join(run, st)) for st in ("gangleri", "har")}
        for io in self.ios.values():
            os.makedirs(io.logdir)
        self.send = ale_leg.LinkSend.for_leg(self.ios, "har", "gangleri", ADDR)
        self.send.web = self.web
        self.addCleanup(self.send.close)

    def npx(self):
        with open(self.npx_log) as fh:
            return json.load(fh)

    def test_fixed_arq_air_wait_scales_with_rate_and_interleaver(self):
        for mode, factor in (("75S", 8), ("75L", 8), ("150S", 4), ("300S", 2), ("600S", 1),
                             ("600L", 8), ("2400S", 1)):
            self.send.arq_mode = mode
            self.assertEqual(self.send.env().get("GALE_RT_ARQ_AIR_FACTOR"), str(factor), mode)

    def test_go_runs_the_spec_s_test_one_way_with_the_env_t3_env_builds_and_the_result_is_read(self):
        self.assertEqual(self.send.rundir, os.path.join(os.path.dirname(self.ios["har"].logdir), "traffic"),
                         "beside the stations' run dirs, where no socket lives")
        self.assertIsNone(self.send.prepare())
        self.send.start()
        self.send.go()
        res, code, log = self.send.result(30)
        self.assertEqual((code, res), (0, roundtrip_result("har", "gangleri")))
        got = self.npx()
        self.assertEqual(got["cwd"], self.web)
        self.assertEqual(got["argv"], ["playwright", "test", "-c", "playwright.roundtrip.config.ts", "--grep",
                                       ale_leg.LEG_SEND_TEST, "--timeout", str(ale_leg.LEG_SEND_TIMEOUT_MS)])
        h, g = self.ios["har"], self.ios["gangleri"]
        self.assertEqual(got["env"], {
            "GALE_A": CALL["har"], "GALE_B": CALL["gangleri"], "GALE_A_ADDR": ADDR["har"], "GALE_B_ADDR": ADDR["gangleri"],
            "GALE_A_URL": aw.KIOSK_ORIGIN.rstrip("/"), "GALE_B_URL": aw.KIOSK_ORIGIN.rstrip("/"),
            "GALE_A_API": str(h.port), "GALE_B_API": str(g.port), "GALE_A_RELAY": h.kiosk, "GALE_B_RELAY": g.kiosk,
            "GALE_RT_OUT": os.path.join(self.send.rundir, "roundtrip"),
            "GALE_RT_JSON": os.path.join(self.send.rundir, "report.json"),
            "GALE_RT_LEG_GO": os.path.join(self.send.rundir, "leg-go"), "GALE_RT_LEG_GO_MS": str(ale_leg.LEG_GO_MS)})
        # Only the core's status is read, for the call each frame shows.
        self.assertEqual(h.reqs + g.reqs, ["status", "status"])
        self.send.close()
        with open(log) as fh:
            text = fh.read()
        self.assertIn(", the go: go", text)
        self.assertNotIn(CALL["har"], text, "the run's files are masked")

    def test_6b_s_runner_runs_the_keep_test_with_its_own_go_and_how_long(self):
        keep = ale_leg.LinkSend.for_leg(self.ios, "har", "gangleri", ADDR, keep=True)
        keep.web = self.web
        self.addCleanup(keep.close)
        self.assertEqual(keep.rundir, os.path.join(os.path.dirname(self.ios["har"].logdir), "traffic-keep"))
        os.environ["FAKE_RESULT_NAME"] = ale_leg.LEG_KEEP_RESULT
        os.environ["FAKE_GO_VAR"] = "GALE_RT_LEG_KEEP_GO"
        self.addCleanup(os.environ.pop, "FAKE_RESULT_NAME", None)
        self.addCleanup(os.environ.pop, "FAKE_GO_VAR", None)
        keep.start()
        keep.go()
        res, code, log = keep.result(30)
        self.assertEqual((code, res), (0, roundtrip_result("har", "gangleri")))
        got = self.npx()
        self.assertEqual(got["argv"][4:6], ["--grep", ale_leg.LEG_KEEP_TEST])
        self.assertEqual(got["env"]["GALE_RT_LEG_KEEP_GO"], os.path.join(keep.rundir, "leg-go"))
        self.assertEqual(got["env"]["GALE_RT_LEG_KEEP_S"], str(ale_leg.LEG_KEEP_S))
        self.assertEqual((got["env"]["GALE_RT_LEG_KEEP_DONE"], got["env"]["GALE_RT_LEG_KEEP_END"]),
                         (os.path.join(keep.rundir, "leg-done"), os.path.join(keep.rundir, "leg-end")))
        self.assertTrue(keep.wait_done(5), "the test ended")
        keep.end()
        self.assertTrue(os.path.exists(keep.end_path), "the leg's r, for the test's frames' window")
        self.assertNotIn("GALE_RT_LEG_GO", got["env"], "3t's test is not started by 6b's go")
        self.assertGreater(ale_leg.LEG_KEEP_S, ale_leg.OLD_BOUND_S)

    def test_the_spec_names_the_keep_test_and_no_other_grep_picks_it(self):
        with open(SPEC_TS, encoding="utf-8") as fh:
            spec = fh.read()
        titles = [m.group(2) for m in re.finditer(r"^test\((['\"])(.*?)\1,", spec, re.M)]
        mine = [t for t in titles if re.search(ale_leg.LEG_KEEP_TEST, t)]
        self.assertEqual(len(mine), 1, titles)
        for grep in (aw.T3_TEST, aw.STAND_TEST, aw.ALE_SEND_TEST, ale_leg.LEG_SEND_TEST):
            self.assertNotRegex(mine[0], grep)
        self.assertNotRegex([t for t in titles if re.search(ale_leg.LEG_SEND_TEST, t)][0], ale_leg.LEG_KEEP_TEST)
        self.assertIn(f"save('{ale_leg.LEG_KEEP_RESULT}', r)", spec)
        self.assertIn("GALE_RT_LEG_KEEP_DONE", spec)
        self.assertIn("GALE_RT_LEG_KEEP_END", spec)
        self.assertIn("process.env.GALE_RT_LEG_KEEP_GO", spec)
        self.assertIn("GALE_RT_LEG_KEEP_S", spec)

    def test_6c_s_runner_runs_the_arq_test_with_its_own_go(self):
        arq = ale_leg.LinkSend.for_leg(self.ios, "har", "gangleri", ADDR, arq=True)
        arq.web = self.web
        self.addCleanup(arq.close)
        self.assertEqual(arq.rundir, os.path.join(os.path.dirname(self.ios["har"].logdir), "traffic-arq"))
        os.environ["FAKE_RESULT_NAME"] = ale_leg.LEG_ARQ_RESULT
        os.environ["FAKE_GO_VAR"] = "GALE_RT_LEG_ARQ_GO"
        self.addCleanup(os.environ.pop, "FAKE_RESULT_NAME", None)
        self.addCleanup(os.environ.pop, "FAKE_GO_VAR", None)
        arq.start()
        arq.go()
        res, code, log = arq.result(30)
        self.assertEqual((code, res), (0, roundtrip_result("har", "gangleri")))
        got = self.npx()
        self.assertEqual(got["argv"][4:6], ["--grep", ale_leg.LEG_ARQ_TEST])
        self.assertEqual(got["env"]["GALE_RT_LEG_ARQ_GO"], os.path.join(arq.rundir, "leg-go"))
        for other in ("GALE_RT_LEG_GO", "GALE_RT_LEG_KEEP_GO", "GALE_RT_LEG_KEEP_S"):
            self.assertNotIn(other, got["env"], "3t's and 6b's tests are not started by 6c's go")

    def test_the_spec_names_the_arq_test_and_no_other_grep_picks_it(self):
        with open(SPEC_TS, encoding="utf-8") as fh:
            spec = fh.read()
        titles = [m.group(2) for m in re.finditer(r"^test\((['\"])(.*?)\1,", spec, re.M)]
        mine = [t for t in titles if re.search(ale_leg.LEG_ARQ_TEST, t)]
        self.assertEqual(len(mine), 1, titles)
        for grep in (aw.T3_TEST, aw.STAND_TEST, aw.ALE_SEND_TEST, aw.ARQ_PW_TEST, ale_leg.LEG_SEND_TEST,
                     ale_leg.LEG_KEEP_TEST):
            self.assertNotRegex(mine[0], grep)
        for t in titles:
            if t != mine[0]:
                self.assertNotRegex(t, ale_leg.LEG_ARQ_TEST)
        self.assertIn(f"save('{ale_leg.LEG_ARQ_RESULT}', ", spec)
        self.assertIn("process.env.GALE_RT_LEG_ARQ_GO", spec)

    def test_stop_ends_the_test_with_nothing_sent(self):
        self.send.start()
        self.send.stop()
        res, code, _ = self.send.result(30)
        self.assertEqual((res, code), (None, 0))

    def test_close_stops_a_test_still_waiting_for_its_go(self):
        self.send.start()
        self.send.close()
        self.assertIsNotNone(self.send.proc.poll())
        self.assertFalse(os.path.exists(self.send.go_path))

    def test_prepare_runs_npm_ci_where_gale_web_has_no_node_modules(self):
        os.rmdir(os.path.join(self.web, "node_modules"))
        self.assertIsNone(self.send.prepare())
        self.assertEqual((self.npx()["argv"], self.npx()["cwd"]), (["ci"], self.web))
        os.environ["FAKE_NPM_EXIT"] = "1"
        self.addCleanup(os.environ.pop, "FAKE_NPM_EXIT", None)
        self.assertEqual(self.send.prepare(), "gale-web has no node_modules, and npm ci exited 1 (log: "
                                              f"{os.path.join(self.send.rundir, 'npm-ci.log')})")

    def test_the_spec_names_the_test_and_no_other_tier_s_grep_picks_it(self):
        with open(SPEC_TS, encoding="utf-8") as fh:
            spec = fh.read()
        titles = [m.group(2) for m in re.finditer(r"^test\((['\"])(.*?)\1,", spec, re.M)]
        mine = [t for t in titles if re.search(ale_leg.LEG_SEND_TEST, t)]
        self.assertEqual(len(mine), 1, titles)
        for grep in (aw.T3_TEST, aw.STAND_TEST, aw.ALE_SEND_TEST):
            self.assertNotRegex(mine[0], grep)
        self.assertIn(f"save('{ale_leg.LEG_SEND_RESULT}', r)", spec)
        self.assertIn("process.env.GALE_RT_LEG_GO", spec)


# A fake ssh: records its arguments, says why on stderr and exits 255, as ssh does when it cannot get in.
FAKE_SSH = r'''#!/usr/bin/env python3
import json, os, sys
with open(os.environ["FAKE_SSH_LOG"], "a") as fh:
    fh.write(json.dumps(sys.argv[1:]) + "\n")
sys.stderr.write("Warning: Permanently added the host key.\n" + os.environ["FAKE_SSH_FAIL"] + "\n")
sys.exit(255)
'''


class Remote(unittest.TestCase):
    """The leg through the real StationIO and on_kiosk, over a fake ssh that cannot get in."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ale-leg.", dir=os.environ.get("TMPDIR") or None)
        self.addCleanup(shutil.rmtree, self.tmp, True)
        bin_ = os.path.join(self.tmp, "bin")
        os.makedirs(bin_)
        ssh = os.path.join(bin_, "ssh")
        with open(ssh, "w") as fh:
            fh.write(FAKE_SSH)
        os.chmod(ssh, os.stat(ssh).st_mode | stat.S_IXUSR)
        self.log = os.path.join(self.tmp, "ssh.argv")
        env = {"PATH": bin_ + os.pathsep + os.environ.get("PATH", ""), "FAKE_SSH_LOG": self.log,
               "FAKE_SSH_FAIL": "user@station.example.invalid: Permission denied (publickey)."}
        saved = {k: os.environ.get(k) for k in env}
        self.addCleanup(lambda: [os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
                                 for k, v in saved.items()])
        os.environ.update(env)

    def test_a_remote_failure_carries_ssh_s_stderr_line_and_no_control_socket_is_forwarded(self):
        ios = {}
        for st in ("gangleri", "har"):
            os.makedirs(os.path.join(self.tmp, st))
            ios[st] = aw.StationIO(st, os.path.join(self.tmp, st), ctl=False)
            ios[st].local = False
            self.addCleanup(ios[st].close)
        lines = []
        rc = ale_leg.leg("gangleri", "har", ios, ADDR, out=lines.append)
        self.assertEqual(rc, 1)
        self.assertEqual(lines, ["FAIL gangleri: SETTINGS: the ssh tunnel to gangleri failed: "
                                 "user@station.example.invalid: Permission denied (publickey)."])
        with open(self.log) as fh:
            argv = json.load(fh)
        forwards = [argv[i + 1] for i, x in enumerate(argv) if x == "-L"]
        self.assertEqual(len(forwards), 2, forwards)                    # the core's port and the kiosk's relay
        self.assertTrue(any(re.fullmatch(r"\d+:127\.0\.0\.1:4100", f) for f in forwards), forwards)
        self.assertTrue(any(f.endswith(":" + aw.KIOSK_SOCK) for f in forwards), forwards)
        self.assertNotIn(aw.CTL_SOCK, json.dumps(argv))

    def test_a_deep_run_dir_still_gives_a_socket_path_under_the_limit(self):
        # the run dir as choice 6 made it from a deep worktree: REPO/local/ale-leg/<UTC>/<station>, the socket 108 bytes
        utc = "20261204T120000Z"
        stem = os.path.join("local", "ale-leg", utc, "har")
        base_path = os.path.join(self.tmp, "r", stem, "har-kiosk.sock")
        pad = aw.SOCKET_PATH_MAX + 1 - len(os.fsencode(base_path))
        run = os.path.join(self.tmp, "r" + "d" * max(pad, 0), stem)
        os.makedirs(run)
        self.assertGreater(len(os.fsencode(os.path.join(run, "har-kiosk.sock"))), aw.SOCKET_PATH_MAX)
        io = aw.StationIO("har", run, ctl=True)
        io.local = False
        self.addCleanup(io.close)
        with self.assertRaises(aw.DriverError) as e:
            io.open()
        self.assertIn("Permission denied", str(e.exception), "ssh was called; no length refusal")
        with open(self.log) as fh:
            argv = json.load(fh)
        forwards = [argv[i + 1] for i, x in enumerate(argv) if x == "-L"]
        socks = [f.split(":")[0] for f in forwards if f.endswith(".sock")]
        self.assertEqual(len(socks), 2, forwards)
        for p in socks:
            self.assertLessEqual(len(os.fsencode(p)), aw.SOCKET_PATH_MAX, p)
            self.assertFalse(p.startswith(run), "the sockets are not in the run dir")
            self.assertEqual(os.path.dirname(p), io.sockdir)
        self.assertEqual(stat.S_IMODE(os.stat(io.sockdir).st_mode), 0o700)
        self.assertTrue(os.path.isfile(os.path.join(run, "ssh.log")), "the log stays in the run dir")
        sockdir = io.sockdir
        io.close()
        self.assertFalse(os.path.exists(sockdir), "the socket directory is removed when the run closes")


class TunnelSockets(unittest.TestCase):
    """The ssh -L local sockets: a short private directory, and a path over the limit refused before ssh."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sock.", dir=os.environ.get("TMPDIR") or None)
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_tunnel_dir_skips_the_refused_and_the_too_deep_roots(self):
        deep = os.path.join(self.tmp, "d" * 100)
        os.makedirs(deep)
        d = aw.tunnel_dir(["/tmp", deep] + aw.tunnel_roots())
        self.addCleanup(os.rmdir, d)
        parent = os.path.dirname(d)
        self.assertNotEqual(parent, os.path.realpath(deep))
        self.assertIn(parent, [os.path.realpath(r) for r in aw.tunnel_roots()])
        self.assertEqual(stat.S_IMODE(os.stat(d).st_mode), 0o700)

    def test_tunnel_dir_with_no_root_that_fits_is_a_driver_error(self):
        deep = os.path.join(self.tmp, "d" * 100)
        os.makedirs(deep)
        with self.assertRaises(aw.DriverError) as e:
            aw.tunnel_dir(["/tmp", "/var/tmp", "/dev/shm", deep, os.path.join(self.tmp, "missing")])
        self.assertIn("107 bytes", str(e.exception))

    def test_the_default_roots_give_a_path_under_the_limit(self):
        d = aw.tunnel_dir()
        self.addCleanup(os.rmdir, d)
        for real in ("/tmp", "/var/tmp", "/dev/shm"):
            self.assertFalse(d == real or d.startswith(real + "/"), d)
        p = os.path.join(d, "x" * (aw.TUNNEL_SOCK_NAME_MAX - len("-kiosk.sock")) + "-kiosk.sock")
        self.assertLessEqual(len(os.fsencode(p)), aw.SOCKET_PATH_MAX)

    def test_a_socket_path_over_the_limit_is_refused_before_ssh(self):
        called = []
        keep = aw.subprocess.Popen
        aw.subprocess.Popen = lambda *a, **k: called.append(a) or keep(["true"])
        try:
            long_ = os.path.join(self.tmp, "x" * aw.SOCKET_PATH_MAX, "har-kiosk.sock")
            with self.assertRaises(aw.DriverError) as e:
                aw.open_tunnel("har", False, 4999, None, self.tmp, long_)
        finally:
            aw.subprocess.Popen = keep
        self.assertEqual(called, [], "ssh was not called")
        self.assertIn("over the 107-byte limit", str(e.exception))
        self.assertEqual(aw.check_sock_path("/run/user/1/gws-x/har-kiosk.sock"), "/run/user/1/gws-x/har-kiosk.sock")
        with self.assertRaises(aw.DriverError):
            aw.check_sock_path("/" + "a" * aw.SOCKET_PATH_MAX)


class Lead(unittest.TestCase):
    """8e, the PTT lead (docs/test-procedure.md, "The PTT lead"): each station's median lead over its keys in the leg,
    against its setting, within LEAD_TOLERANCE_MS (one 141B tone period)."""

    def setUp(self):
        self.saved = ale_leg.ctl
        # each "io" here is its controller's status, its node's records (status.arq.tx) only when asked for them
        ale_leg.ctl = lambda io, req: io if req.get("arq") == "history" else dict(io, arq={})

    def tearDown(self):
        ale_leg.ctl = self.saved

    @staticmethod
    def arq(leads, set_ms, at=KEEP_T0 + 10, stamp="ptt_up"):
        return {"tx": [{"result": "sent", "ptt_on": ale_leg.utc(at + i), "lead_ms": x, "lead_set_ms": set_ms,
                        "lead_stamp": stamp} for i, x in enumerate(leads)]}

    def check(self, statuses, since=KEEP_T0):
        lines = []
        return ale_leg.lead_checks(statuses, since, lines.append), lines

    def test_a_lead_on_its_setting_passes_and_the_pi_s_old_stamp_fails_by_draws_ptt_s_run(self):
        # choice 6, 2026-12-02: the Pi stamped PTT on before draws-ptt ran (113 to 115 ms against 100); gale-key 52
        gangleri = {"arq": self.arq([52.4, 52.1, 52.6], 50),
                    "ale": {"key_leads": [{"what": "responding", "ptt_on": KEEP_T0 + 5, "lead_ms": 52.3,
                                           "lead_set_ms": 50, "stamp": "ptt_up"}]}}
        har = {"arq": self.arq([114.0, 113.0, 115.0, 114.0], 100, stamp="before_ptt")}
        rc, lines = self.check({"gangleri": gangleri, "har": har})
        self.assertEqual(rc, 1)
        self.assertEqual(lines, [
            "MEASURED gangleri: the PTT lead, PTT on to the audio's start: 4 keys (3 ARQ, 1 ALE), least 52.1 ms, median "
            "52.4 ms, most 52.6 ms, set to 50 ms",
            "PASS gangleri: the PTT lead: median 52.4 ms, +2.4 ms off its setting 50 ms, within 8 ms (one 141B tone "
            "period)",
            "MEASURED har: the PTT lead, PTT on to the audio's start: 4 keys (4 ARQ, 0 ALE), least 113.0 ms, median 114.0 "
            "ms, most 115.0 ms, set to 100 ms; 4 stamped before PTT was asked on (a draws-txwav before ptt_order)",
            "FAIL har: the PTT lead: median 114.0 ms, +14.0 ms off its setting 100 ms, past 8 ms (one 141B tone period)"])

    def test_the_tolerance_is_both_ways_and_8_ms_passes(self):
        for leads, ok in (([108.0], True), ([108.1], False), ([92.0], True), ([91.9], False)):
            rc, lines = self.check({"har": {"arq": self.arq(leads, 100)}})
            self.assertEqual(rc, 0 if ok else 1, lines)

    def test_no_key_no_one_setting_or_a_key_from_before_the_leg_fails(self):
        rc, lines = self.check({"har": {"arq": {"tx": []}, "ale": {}}})
        self.assertEqual((rc, lines), (1, ["FAIL har: the PTT lead: no key in this leg told its lead (status.arq.tx, "
                                           "status.ale.key_leads)"]))
        rc, lines = self.check({"har": {"arq": self.arq([101.0], 100, at=KEEP_T0 - 60)}})
        self.assertEqual(rc, 1, "a key before the leg is not this leg's")
        old = {"arq": {"tx": self.arq([101.0], None)["tx"] + self.arq([102.0], 100, at=KEEP_T0 + 20)["tx"]}}
        rc, lines = self.check({"har": old})
        self.assertEqual(rc, 1)
        self.assertIn("FAIL har: the PTT lead: its keys do not report the one lead they were set to (100, None)", lines)


class CasBreakdown(unittest.TestCase):
    """6c's MEASURED line for CAS-1's set-up, broken down from both controllers' status.arq: choice 6's records of
    2026-12-02 (PHYSICAL LINK REQUEST to FULL RESET ACK, 15378 ms), Har calling, Gangleri called."""

    @staticmethod
    def tx(typ, at, ordered, ptt, audio, air):
        u = "2026-12-02T04:13:"
        return {"at": u + at, "result": "sent", "frames": [{"type": typ}], "air_s": air, "ordered_at": u + ordered,
                "ptt_on": u + ptt, "audio_start": u + audio}

    def after(self):
        u = "2026-12-02T04:13:"
        har = {"tx": [self.tx("PHYSICAL LINK REQUEST", "16.004", "16.222", "16.454", "16.567", 2.205),
                      self.tx("FULL RESET CMD", "25.035", "25.249", "25.480", "25.594", 1.605)],
               "rx": [{"at": u + "23.533", "type": "PHYSICAL LINK ACCEPTED", "result": "to the node"},
                      {"at": u + "31.382", "type": "FULL RESET ACK", "result": "to the node"}]}
        gangleri = {"tx": [self.tx("PHYSICAL LINK ACCEPTED", "20.628", "20.724", "20.955", "21.010", 2.205),
                           self.tx("FULL RESET ACK", "29.057", "29.124", "29.381", "29.436", 1.605)],
                    "rx": [{"at": u + "19.126", "type": "PHYSICAL LINK REQUEST", "result": "to the node"},
                           {"at": u + "27.555", "type": "FULL RESET CMD", "result": "to the node"}]}
        return {"har": har, "gangleri": gangleri}

    def test_the_set_up_is_accounted_burst_by_burst(self):
        since = ale_leg.epoch("2026-12-02T04:13:10.000Z")
        legs, why = ale_leg.cas_breakdown("har", "gangleri", self.after(), since)
        self.assertIsNone(why)
        self.assertEqual(sum(x["ms"] for x in legs), 15378, "the legs sum to the set-up")
        for x in legs:
            parts = (x["guard"] or 0) + x["order"] + x["to_ptt"] + x["lead"] + x["silence"] + x["preamble"] + \
                x["block_ms"] + x["tail"] + x["end"]
            self.assertLessEqual(abs(parts - x["ms"]), 2, x)  # each stamp rounded to the ms
        self.assertEqual([(x["short"], x["from"], x["blocks"], x["guard"]) for x in legs],
                         [("PLR", "har", 2, None), ("PLA", "gangleri", 2, 1502), ("FRC", "har", 1, 1502),
                          ("FRA", "gangleri", 1, 1502)])
        self.assertEqual(ale_leg.cas_line("har", 15378, legs),
                         "MEASURED har: CAS-1 set-up (PHYSICAL LINK REQUEST to its FULL RESET ACK): 15378 ms, accounted, "
                         "15378 ms by the bursts' stamps: 4 bursts, none sent again (PLR from har, PLA from gangleri, FRC "
                         "from har, FRA from gangleri); on the air 6020 ms (600S preambles 4 x 600, interleaver blocks "
                         "2+2+1+1 x 600, filter tails 20); lead silence 4 x 200; rx_guard 1502+1502+1502 (4506); the "
                         "receivers' end of burst and hand-over to the node 2169 (--rx-gap 500 each); key order to audio "
                         "1288 (order to PTT on 951, PTT on to audio 337); build and checks to the order 595")
        # 6020 + 4 x 200 + 4506 + 2169 + 1288 + 595 = 15378: nothing left unexplained

    def test_fixed_mode_setup_uses_the_modem_block_span(self):
        for mode, span in (("75S", 600), ("150S", 600), ("75L", 4800)):
            after = self.after()
            for st in after.values():
                for tx in st["tx"]:
                    tx.update(mode=mode, air_s=0.405 + 2 * span / 1000)
            legs, why = ale_leg.cas_breakdown("har", "gangleri", after, 0)
            self.assertIsNone(why)
            self.assertEqual([(x["preamble"], x["blocks"], x["tail"]) for x in legs], [(span, 1, 5)] * 4)
            self.assertIn(f"{mode} preambles 4 x {span}", ale_leg.cas_line("har", None, legs))

    def test_a_burst_with_no_stamps_or_never_handed_over_is_not_broken_down(self):
        after = self.after()
        del after["gangleri"]["tx"][0]["ordered_at"]
        self.assertEqual(ale_leg.cas_breakdown("har", "gangleri", after, 0)[1],
                         "gangleri's PHYSICAL LINK ACCEPTED carries no ordered_at (a gale-rx before the set-up's stamps)")
        after = self.after()
        after["har"]["rx"].pop()
        self.assertEqual(ale_leg.cas_breakdown("har", "gangleri", after, 0)[1],
                         "har's node was handed no FULL RESET ACK after gangleri keyed it")


class ScanPickWait(unittest.TestCase):
    """The LQA step restarts gale-rx, so its scanner starts in a WWV block: the pick waits for it to scan (choice 6,
    2026-12-09: "its scanner reads state wwv, not scan")."""

    def run_wait(self, answers, wait_s=60):
        seq = iter(answers)
        clock = [0.0]
        keep = ale_leg.scan_pick
        ale_leg.scan_pick = lambda io: next(seq)
        self.addCleanup(setattr, ale_leg, "scan_pick", keep)
        slept = []

        def sleep(n):
            slept.append(n)
            clock[0] += n
        return ale_leg.scan_pick_wait(None, wait_s, sleep, lambda: clock[0]), slept

    WWV = (None, "14BALE", "amateur", "its scanner reads state wwv, not scan, so it would hear no call")

    def test_waits_through_the_wwv_block_and_returns_the_pick(self):
        got, slept = self.run_wait([self.WWV, self.WWV, ("03DALE", "14BALE", "amateur", "")])
        self.assertEqual(got[0], "03DALE")
        self.assertEqual(len(slept), 2)

    def test_gives_up_after_the_wait(self):
        got, slept = self.run_wait([self.WWV] * 50, wait_s=20)
        self.assertIsNone(got[0])
        self.assertIn("not scan", got[3])
        self.assertLessEqual(sum(slept), 25)

    def test_another_refusal_comes_back_at_once(self):
        other = (None, "14BALE", "amateur", "its scanner names no automatic-control amateur channel but its park (trim_channels: 1)")
        got, slept = self.run_wait([other])
        self.assertEqual(got, other)
        self.assertEqual(slept, [])


class LqaSweep(unittest.TestCase):
    plan = ["ZULU", "ALPHA", "BRAVO"]
    quality = [(4, 25), (1, 20), (1, 10)]

    def sweep(self, silent=(), *, reuse=None, seed=False, defect=None, payload=False, expected=0):
        scanner = dict(state="scan", trim_channels=self.plan, channel_labels=self.plan[:1])
        scan = {"receivers": [dict(services=["svc"], scanner=scanner)]}
        status = {"radios": [dict(transmit=True, radioChannel=self.plan[1])]}
        ios = {st: SimpleNamespace(station=st, ctl=True, ctl_status=lambda: status) for st in ADDR}
        calls = dict(ale=dict(lqa_poll=True, lqa_select=True))
        stores = {st: {} for st in ADDR}
        if seed:
            for st, peer in (("har", "gangleri"), ("gangleri", "har")):
                for pick, (ber, sinad) in zip(self.plan, self.quality):
                    age = 12 if st == "gangleri" and pick == "BRAVO" else 5
                    stores[st][pick] = dict(service="svc", to=ADDR[peer], channel=pick, age_s=age,
                                            rx=dict(ber=ber, sinad=sinad), tx=dict(ber=ber, sinad=sinad))
            if defect:
                st, change = defect
                stores[st]["BRAVO"].update(change)
        self.events, self.lines = [], []

        def control(io, req):
            store = stores[io.station]
            if req["cmd"] == "status":
                return {"ale": {"lqa": list(store.values()), "lqa_max_age_s": 60 if io.station == "gangleri" else 90}}
            self.assertEqual(req, dict(cmd="ale_lqa_channel", service="svc", to=ADDR["gangleri"]))
            self.events.append("rank")
            return dict(ok=True, ranked=True, channel=min(store, key=lambda ch: aw.lqa_score(store[ch])))

        def walk(io, drv, to, channel, asked, polled=False):
            if polled:
                self.assertTrue(channel.startswith("poll:"))
                pick = channel[5:]
                self.events.append(pick)
                asked.append(("ale.confirm-poll", {}))
                state = "failed" if pick in silent else "polled"
                if state == "polled":
                    ber, sinad = self.quality[self.plan.index(pick)]
                    for st, peer in (("har", "gangleri"), ("gangleri", "har")):
                        stores[st][pick] = dict(service="svc", to=ADDR[peer], channel=pick, age_s=0,
                                                rx=dict(ber=ber, sinad=sinad), tx=dict(ber=ber, sinad=sinad))
            else:
                self.assertEqual(channel, "lqa-ranked")
                pick = min(stores["har"], key=lambda ch: aw.lqa_score(stores["har"][ch]))
                stores["har"][pick]["age_s"] = 0
                self.events.append(("call", pick))
                asked.extend([("ale.confirm-ranked", {}), ("ale.confirm-line", {"channel": pick})])
                state = "linked"
            calls["calls"] = [dict(to=to, state=state, channel=pick,
                                   why="no response (2 calls)" if state == "failed" else "")]
            line = SimpleNamespace(slots={"_id": "ale.call-" + state, "lqa": stores["har"].get(pick)},
                                   text=f"{pick} ID-991 7100000 Hz")
            return (state, line), [pick]

        with (patch.object(aw, "line_call", return_value=scan),
              patch.object(aw, "ale_calls_read", return_value=calls),
              patch.object(aw, "ale_answers_walk", return_value=("ON", [])),
              patch.object(aw, "ale_call_walk", side_effect=walk),
              patch.object(aw, "ale_end_walk", return_value=("ALPHA 7100000 Hz", [])),
              patch.object(aw, "book_lqa", side_effect=lambda x: x),
              patch.object(aw, "lines_show", side_effect=lambda lines, tag: dict(lines).get(tag)),
              patch.object(ale_leg, "ctl", side_effect=control),
              patch.object(ale_leg.mode_table, "record") as record):
            with patch.dict(os.environ, GALE_ALE_CALLER="har", GALE_ALE_CALLED="gangleri"):
                os.environ.pop("GALE_LQA_REUSE_S", None)
                if reuse is not None:
                    os.environ["GALE_LQA_REUSE_S"] = reuse
                if payload:
                    import payload_modes_leg
                    with (patch.object(aw, "on_kiosk", side_effect=lambda io, fn: fn(None)),
                          patch("builtins.print", side_effect=self.lines.append)):
                        if expected == 2:
                            with self.assertRaisesRegex(payload_modes_leg.Refused, "GALE_LQA_REUSE_S"):
                                payload_modes_leg.poll_channel(ios, ADDR, "svc")
                        else:
                            self.assertEqual(payload_modes_leg.poll_channel(ios, ADDR, "svc"), "ALPHA")
                else:
                    rc = ale_leg.lqa_leg("har", "gangleri", ios, ADDR, lambda io, fn: fn(None), self.lines.append)
                    self.assertEqual(rc, expected, self.lines)
        self.record = record
        for private in self.plan + ["ID-991", "7100000"]:
            self.assertNotIn(private, str(self.lines) + str(record.call_args_list))

    def test_reuse_calls_stored_best_and_payload_selects_it(self):
        for payload in (False, True):
            with self.subTest(payload=payload):
                with patch.object(ale_leg.time, "monotonic", return_value=100), patch.object(ale_leg.time, "time", return_value=112):
                    self.sweep(seed=True, reuse="60", payload=payload)
                self.assertEqual(self.events, ["rank"] if payload else ["rank", ("call", "ALPHA")])
                lines = [line for line in self.lines if line.startswith("REUSE")]
                self.assertEqual(len(lines), 1)
                self.assertEqual(lines[0], "REUSE LQA poll 1970-01-01T00:01:40Z (oldest channel 3, age 12.0 s)")

    def test_reuse_requires_the_whole_plan_on_both_stations(self):
        for station in ADDR:
            for change in (dict(age_s=60), dict(to="other"), dict(tx={}), dict(failed=True)):
                for payload in (False, True):
                    with self.subTest(station=station, change=change, payload=payload):
                        self.sweep(seed=True, reuse="60", defect=(station, change), payload=payload)
                        self.assertEqual(self.events, self.plan + ["rank"] + ([] if payload else [("call", "ALPHA")]))
                        self.assertFalse(any(line.startswith("REUSE") for line in self.lines))

    def test_reuse_refuses_invalid_or_excessive_age(self):
        for value in ("61", "0", "-1", "nan", ""):
            with self.subTest(value=value):
                self.sweep(seed=True, reuse=value, expected=2)
                self.assertEqual(self.events, [])
                self.assertIn("GALE_LQA_REUSE_S", self.lines[-1])
                self.sweep(seed=True, reuse=value, payload=True, expected=2)
                self.assertEqual(self.events, [])

    def test_plan_order_and_stored_best(self):
        self.sweep(seed=True)
        self.assertEqual(self.events, self.plan + ["rank", ("call", "ALPHA")])
        self.assertEqual([line for line in self.lines if "BER" in line], [
            f"PASS LQA channel {i}: rx BER {ber} SINAD {sinad}, tx BER {ber} SINAD {sinad}, 0 s old"
            for i, (ber, sinad) in enumerate(self.quality, 1)])

    def test_silent_channel_does_not_stop_sweep(self):
        self.sweep(["ALPHA"])
        self.assertIn("LQA channel 2: no answer", self.lines)
        self.assertEqual(self.events, self.plan + ["rank", ("call", "BRAVO")])
        self.assertFalse(any(line.startswith(("FAIL", "LINK QUALITY")) for line in self.lines))

    def test_all_silent_is_link_quality_without_ranked_call(self):
        self.sweep(self.plan)
        self.assertEqual(self.events, self.plan)
        for i in range(1, 4):
            self.assertIn(f"LQA channel {i}: no answer", self.lines)
        self.assertTrue(ale_leg.lq.is_line(self.lines[-1]))
        self.assertFalse(any(line.startswith("FAIL") for line in self.lines))
        self.record.assert_called_once_with("ale", "har", False, miss=self.lines[-1])


class LqaConfScript(unittest.TestCase):
    def test_the_restart_skips_the_scanners_opening_wwv_block(self):
        for on in (True, False):
            script = ale_leg.lqa_conf_script(on)
            self.assertIn(ale_leg.LEG_SCAN_PY, script)
            self.assertLess(script.index("raise SystemExit(leg_scan("), script.index("systemctl restart gale-rx"))

    def test_the_restart_is_preceded_by_a_reset_failed_so_it_cannot_trip_the_start_limit(self):
        """#202: choice 6 restarted gale-rx past StartLimitBurst=5 in 10 min; the harness resets the unit first."""
        for on in (True, False):
            lines = ale_leg.lqa_conf_script(on).splitlines()
            reset = next(i for i, x in enumerate(lines) if "systemctl reset-failed gale-rx" in x)
            restart = next(i for i, x in enumerate(lines) if "systemctl restart gale-rx" in x)
            self.assertEqual(reset + 1, restart)

    def test_the_wait_for_a_scanning_scanner_is_the_ordinary_60_s_cap(self):
        """#203 item 7: SCAN_WAIT_S was 420 s, to outlast a WWV block the restart now skips (ROADMAP 4.1 rule 5)."""
        self.assertLessEqual(ale_leg.SCAN_WAIT_S, 60)


import subprocess  # noqa: E402


class LqaUndo(unittest.TestCase):
    """#203 item 2: the LQA poll's gale-rx.conf edit is undone as it was, and an undo that fails fails the step."""

    def script(self, tmp, conf_text, *steps):
        home = os.path.join(tmp, "home")
        d = os.path.join(home, ".local/share/greybeard-ale/private/rx-sched")
        os.makedirs(d)
        conf = os.path.join(d, "gale-rx.conf")
        with open(conf, "w") as f:
            f.write(conf_text)
        bin_ = os.path.join(tmp, "bin")
        os.makedirs(bin_)
        with open(os.path.join(bin_, "sudo"), "w") as f:
            f.write("#!/bin/sh\nexit 0\n")
        os.chmod(os.path.join(bin_, "sudo"), 0o755)
        env = dict(os.environ, HOME=home, PATH=bin_ + os.pathsep + os.environ["PATH"])
        rcs = [subprocess.run(["bash", "-s"], input=ale_leg.lqa_conf_script(on), env=env, capture_output=True,
                              text=True).returncode for on in steps]
        with open(conf) as f:
            return rcs, f.read()

    def test_the_undo_restores_the_values_the_file_held(self):
        import tempfile
        mine = "a = 1\nale-lqa-poll = no\nale-lqa-max-age-s = 60\nb = 2\n"
        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR") or None) as tmp:
            rcs, text = self.script(tmp, mine, True, False)
        self.assertEqual(rcs, [0, 0])
        self.assertEqual(sorted(text.splitlines()), sorted(mine.splitlines()), text)

    def test_a_file_with_no_lqa_lines_has_none_again(self):
        import tempfile
        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR") or None) as tmp:
            rcs, text = self.script(tmp, "a = 1\n", True, False)
        self.assertEqual((rcs, text), ([0, 0], "a = 1\n"))

    def test_an_undo_with_nothing_saved_changes_nothing_and_says_so(self):
        import tempfile
        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR") or None) as tmp:
            rcs, text = self.script(tmp, "ale-lqa-poll = no\n", False)
        self.assertEqual((rcs, text), ([4], "ale-lqa-poll = no\n"))

    def walk(self, conf_results, reads, on_kiosk=None):
        """lqa_leg with lqa_conf and the core read stubbed: conf_results answers each lqa_conf call (on, then undo)."""
        calls = []
        answers = iter(conf_results)
        reads = iter(reads)
        keep = (ale_leg.lqa_conf, ale_leg.aw.ale_calls_read)
        ale_leg.lqa_conf = lambda io, on, out: calls.append((io.station, on)) or next(answers)
        ale_leg.aw.ale_calls_read = lambda io: {"ale": next(reads)}

        def nope(io, f):
            raise ale_leg.aw.NotApplicable("stop here")
        self.addCleanup(lambda: (setattr(ale_leg, "lqa_conf", keep[0]), setattr(ale_leg.aw, "ale_calls_read", keep[1])))
        lines = []
        io = lambda n: type("IO", (), {"station": n})()  # noqa: E731
        rc = ale_leg.lqa_leg("har", "gangleri", {"har": io("har"), "gangleri": io("gangleri")}, {},
                             on_kiosk=on_kiosk or nope, out=lines.append)
        return rc, calls, lines

    OFF = {"radio": True, "lqa_poll": False, "lqa_select": False}
    ON = {"radio": True, "lqa_poll": True, "lqa_select": True}

    def test_a_station_whose_edit_failed_is_still_undone(self):
        rc, calls, lines = self.walk([False, True], [self.OFF, self.OFF])
        self.assertEqual(rc, ale_leg.EXIT_HARNESS, lines)   # the opt-in is the step's fixture: a harness fault
        self.assertTrue([x for x in lines if x.startswith("HARNESS FAULT har: the opt-in")], lines)
        self.assertEqual(calls[:2], [("har", True), ("har", False)], "the edit was sent: the undo runs")

    def test_an_undo_that_fails_fails_the_step(self):
        # both stations opt in, the walk then stops (not run, exit 4); each undo fails
        rc, calls, lines = self.walk([True, True, False, False], [self.OFF, self.ON, self.OFF, self.ON, self.ON, self.ON])
        self.assertEqual(rc, ale_leg.EXIT_HARNESS, lines)
        self.assertIn("were not put back as they were", lines[-1])
        self.assertTrue(lines[-1].startswith("HARNESS FAULT "), lines[-1])

    def test_an_undo_the_core_does_not_show_fails_the_step(self):
        rc, calls, lines = self.walk([True, True, True, True], [self.OFF, self.ON, self.OFF, self.ON, self.ON, self.ON])
        self.assertEqual(rc, ale_leg.EXIT_HARNESS, lines)
        self.assertTrue([x for x in lines if "were not put back" in x], lines)

    def test_a_failed_walk_outranks_a_failed_undo(self):
        """Finding 5: a failure of what the step tests stays a failure (1) when its undo also fails (5)."""
        def fails(io, f):
            raise ale_leg.aw.DriverError("the kiosk did not answer")
        try:
            rc, calls, lines = self.walk([True, True, False, False],
                                         [self.OFF, self.ON, self.OFF, self.ON, self.ON, self.ON], on_kiosk=fails)
        except ale_leg.aw.DriverError:
            self.skipTest("the walk lets a driver error through: no walk result to rank")
        self.assertNotEqual(rc, ale_leg.EXIT_HARNESS, lines)

    def test_a_clean_undo_keeps_the_walk_s_own_result(self):
        rc, calls, lines = self.walk([True, True, True, True], [self.OFF, self.ON, self.OFF, self.ON, self.OFF, self.OFF])
        self.assertEqual(rc, ale_leg.EXIT_NOT_RUN, lines)


class CollectiveCalls(unittest.TestCase):
    @staticmethod
    def link_row(to="BOOKDEF", role="caller", service="svc"):
        return dict(to=to, role=role, service=service, channel="", since=ale_leg.utc(100))

    def test_collective_link_selects_responder_after_unrelated_rows(self):
        io = types_ns(peer_addresses={"svc": ["DEF", "BOOKDEF"]})
        for name in ("DEF", "BOOKDEF"):
            with self.subTest(name=name):
                match = self.link_row(name)
                view = {"linked": [self.link_row(role="called"), self.link_row("OTHER"), match]}
                self.assertIs(aw.collective_link(io, "DEF", view), match)

    def test_collective_link_requires_live_caller_to_responder(self):
        io = types_ns(peer_addresses={"svc": ["DEF", "BOOKDEF"]})
        for rows in ([], [self.link_row(role="called")], [self.link_row("OTHER")],
                     [self.link_row(service="other")]):
            with self.subTest(rows=rows), self.assertRaisesRegex(
                    aw.DriverError, "BOOK: no live caller link to the collective responder"):
                aw.collective_link(io, "DEF", {"linked": rows})

    def run_collective(self, end_reason):
        events, lines = [], []
        statuses = {st: dict(last=[], answer_keys=0) for st in ("a", "b")}
        ios = {st: types_ns(ctl_status=lambda self, st=st: dict(ok=True, ale=dict(statuses[st]))) for st in statuses}
        def call(io, driver, to, **kwargs):
            events.append(to)
            kwargs["call_view"].update(linked=[self.link_row()])
            self.assertEqual(kwargs["book_address"], "DEF")
            kind = {"ABC,DEF": "group", "@@?": "anycall", "@?@": "allcall"}[to]
            silent = kind == "allcall"
            state = "ended" if silent else "linked"
            statuses["a"].update(last=[dict(role="caller", to=to, result="released" if silent else state, call=kind)])
            if kind == "anycall":
                return ("failed", ""), []
            statuses["b"].update(last=[dict(role="called", to="ABC", result="received" if silent else state,
                                            call=kind, slot=None if silent else 1, in_slot=True, addresses=to)])
            statuses["b"]["answer_keys"] += int(not silent)
            return (state, ""), []

        def end(io, driver, to, *, mark, **kwargs):
            events.append(("end", to, kwargs.get("link_to")))
            mark("r")
            mark("question")
            for st in statuses.values():
                row = st["last"][0]
                st["last"].insert(0, dict(row, result="released", why=end_reason))

        ios["a"].peer_addresses = {"svc": ["DEF", "BOOKDEF"]}
        with (patch.object(ale_leg, "answers_read", return_value=("ON", 0)),
              patch.object(aw, "ale_call_walk", side_effect=call), patch.object(aw, "ale_end_walk", side_effect=end),
              patch.object(aw, "ale_book_read", side_effect=AssertionError("extra BOOK walk")),
              patch.object(ale_leg, "watch_call") as watch,
              patch.object(ale_leg.time, "time", return_value=110),
              patch.object(ale_leg.time, "monotonic", side_effect=[0, 0, 7, 7]),
              patch.object(ale_leg.mode_table, "record") as record):
            watch.return_value.judge.return_value = "LINK QUALITY"
            rc = ale_leg.collective_leg("a", "b", ios, {"a": "ABC", "b": "DEF"}, kiosk, lines.append)
            self.assertEqual(events, ["ABC,DEF", ("end", "ABC,DEF", "BOOKDEF"), "@@?", "@?@"])
            self.assertEqual(record.call_args_list[1].args[-1], "LINK QUALITY")
            return rc, lines, [r.args[2] for r in record.call_args_list]

    def test_kiosk_walk_records_fresh_outcomes_and_link_quality(self):
        rc, lines, passed = self.run_collective("released")
        self.assertEqual(rc, 0, lines)
        self.assertEqual(passed, [True, False, True])
        self.assertIn(f"group BOOK linked-at={ale_leg.utc(100)} r-pressed-at={ale_leg.utc(110)} "
                      f"question-at={ale_leg.utc(110)}", lines)

    def test_twa_after_apparent_book_success_fails(self):
        rc, lines, passed = self.run_collective(ale_leg.TWA_WHY)
        self.assertEqual(rc, 1, lines)
        self.assertFalse(passed[0])
        self.assertTrue(any("FAIL group" in line and "Twa" in line for line in lines))

    def test_late_r_is_not_pressed(self):
        a, _ = pair()
        lines = []
        view = {"linked": [self.link_row("DEF")]}
        with (patch.object(ale_leg.time, "time", return_value=126),
              self.assertRaisesRegex(aw.DriverError, "r too late.*Twa.*margin")):
            ale_leg.collective_end(a, a, "DEF", "group", view, lines.append, target="ABC,DEF")
        self.assertIn("r-pressed-at=- question-at=-", lines[0])
        self.assertNotIn("r", a.pressed)

    def test_question_timeout_reports_expected_name_and_screen_before_home(self):
        a, _ = pair()
        a.calls = [("15:00:01Z", "OTHER", "linked", "")]
        with self.assertRaises(aw.DriverError) as caught:
            aw.ale_end_walk(a, a, "EXPECTED", mark=lambda event: 0, call_view={"calls": [{"channel": a.api_channel}]})
        self.assertIn("expected to=EXPECTED", str(caught.exception))
        self.assertIn(W("book-ale-end.ask", {"to": "OTHER"}), str(caught.exception))
        self.assertNotIn(a.api_channel, str(caught.exception))
        self.assertNotIn("y", a.pressed)

    def test_appendix_a_outcomes(self):
        for kind, target, slot in (("group", "ABC,DEF", 1), ("anycall", "@@?", 16), ("allcall", "@?@", None)):
            silent = kind == "allcall"
            sent = dict(role="caller", call=kind, to=target, result="released" if silent else "linked")
            received = dict(role="called", call=kind, to="ABC", result="received" if silent else "linked",
                            slot=slot, in_slot=not silent, addresses=target)
            def judge(keys, **changes):
                return ale_leg.collective_judge(kind, "ABC", "DEF", "ended" if silent else "linked",
                                                [sent], [dict(received, **changes)], keys)
            self.assertTrue(judge(int(not silent)))
            self.assertFalse(judge(int(silent)))
            self.assertFalse(judge(int(not silent), to="XYZ"))
            self.assertFalse(judge(int(not silent), slot=2 if kind == "group" else 17))
            if not silent:
                self.assertFalse(judge(1, in_slot=False))
                self.assertFalse(judge(1, result="refused"))

    def test_anycall_over_five_words_requires_proven_silence(self):
        sent = [dict(role="caller", call="anycall", to="@@?", result="failed", why="no slotted response")]
        heard = [dict(role="called", call="anycall", to="ABCD", result="silent")]
        args = ("anycall", "ABCD", "EFGH", "failed", sent)
        self.assertTrue(ale_leg.collective_judge(*args, heard, 0))
        self.assertFalse(ale_leg.collective_judge(*args, [], 0))
        self.assertFalse(ale_leg.collective_judge(*args, heard, 1))


class StationIOReopens(unittest.TestCase):
    def test_a_closed_station_opens_again(self):
        """lqa_conf closes the station's links across a gale-rx restart and reads its controller again: close() must
        leave open() free to make the tunnel anew (it once left the port set, so the second open did nothing and the
        read failed for the whole wait: choice 6's LQA step on Har, 2026-12-09)."""
        here = aw.socket.gethostname().split(".")[0]
        io = aw.StationIO(here)
        io.open()
        self.assertEqual(io.port, aw.CORE_PORT)
        io.close()
        self.assertIsNone(io.port)
        io.open()
        self.assertEqual((io.port, io.ctl), (aw.CORE_PORT, aw.CTL_SOCK))
        io.close()
        remote = aw.StationIO("nowhere", ctl=True)
        remote.local = False
        remote.port = 4321
        remote.close()
        self.assertFalse(getattr(remote, "port", None), "a remote station's port is cleared with its tunnel")


class StationIONoCtl(unittest.TestCase):
    def test_ctl_false_drops_the_control_socket_alone(self):
        here = aw.socket.gethostname().split(".")[0]
        io = aw.StationIO(here, ctl=False)
        io.open()
        self.assertEqual((io.port, io.ctl, io.kiosk), (aw.CORE_PORT, None, aw.KIOSK_SOCK))
        with self.assertRaises(aw.DriverError):
            io.ctl_status()
        io = aw.StationIO(here)
        io.open()
        self.assertEqual((io.ctl, io.kiosk), (aw.CTL_SOCK, aw.KIOSK_SOCK), "T2 and T3 as before")


if __name__ == "__main__":
    unittest.main()
