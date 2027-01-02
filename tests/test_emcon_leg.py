"""tools/emcon_leg.py: choice 6's EMCON step, its verdicts and its restore on every path.

  python3 -I tests/test_emcon_leg.py

No station: each station is a fake core (the line API: status, services_list, key_status, bbs_get, bbs_set, emcon,
standing_off; status.keying.grants is the controller's) with a fake station controller and gale-key behind it, and the kiosk walks are stand-ins that act on it
as the screens' acts do. Time is a fake clock.
"""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "tools"))

import emcon_leg as el  # noqa: E402
import gale_sheet  # noqa: E402

W = gale_sheet.words   # a stand-in kiosk draws the default profile's words, as a kiosk does

SVC = "amateur"


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


class Station:
    """A station's core with its controller and (where fitted) gale-key. ctl_keeps / gk_keeps: modes a broken
    controller or gale-key keeps through EMCON; core_keeps: modes a broken core keeps."""

    def __init__(self, name, modes=("ale", "routing", "machine", "auto_qsl"), head=False, emcon=False,
                 ctl_keeps=(), gk_keeps=(), core_keeps=(), written=0, routing=False, machine=False, ack="off"):
        self.station, self.modes, self.head, self.emcon = name, list(modes), head, emcon
        self.core, self.ctl, self.gk = set(), set(), set()
        self.ctl_keeps, self.gk_keeps, self.core_keeps = set(ctl_keeps), set(gk_keeps), set(core_keeps)
        self.written = written
        self.bbs = {"machine_mode": machine, "ack": ack, "routing": routing}
        self.asked = []
        self.keyed, self.used = False, 3
        self.reply = {"ok": False, "error": "EMCON is on: no ALE call is placed until it is off; nothing sent"}

    def grant(self, m):
        if m != "ale":
            self.core.add(m)
        self.ctl.add(m)
        if not self.head:
            self.gk.add(m)

    def api(self, req):
        cmd = req["cmd"]
        self.asked.append(cmd)
        if cmd == "status":
            k = {"standing": sorted(self.core), "gale_key_fitted": not self.head, "held": 0,
                 "grants": [{"service": SVC, "mode": m} for m in sorted(self.ctl)]}
            return {"ok": True, "emcon": self.emcon, "station": self.station, "written": self.written, "queued": 0, "keying": k}
        if cmd == "identity_get":
            return {"ok": True, "identities": []}
        if cmd == "ale_call_prepare":
            assert self.emcon and not (self.core or self.ctl or self.gk)
            assert req == {"cmd": cmd, "service": SVC, "to": "PEER"}
            return self.reply
        if cmd == "services_list":
            return {"ok": True, "services": [{"service": SVC, "automatic_modes": self.modes}]}
        if cmd == "bbs_get":
            return dict({"ok": True}, **self.bbs)
        if cmd == "bbs_set":
            for k in ("machine_mode", "ack", "routing"):
                if k in req:
                    self.bbs[k] = req[k]
            return {"ok": True}
        if cmd == "emcon":
            if req["on"] == "N" and self.emcon and req.get("confirm") != "Y":   # the core asks first
                return {"ok": True, "emcon": True, "released": False, "prepare_id": "p1",
                        "confirm": {"waiting": 0, "queued": 0, "written": 0, "answers": 0, "timed": 0, "automatic": []}}
            self.emcon = req["on"] == "Y"
            if self.emcon:
                self.core &= self.core_keeps
                self.ctl &= self.ctl_keeps
                self.gk &= self.gk_keeps
            return {"ok": True, "emcon": self.emcon}
        if cmd == "standing_off":
            m = req["mode"]
            self.core.discard(m)
            self.ctl.discard(m)
            self.gk.discard(m)
            return {"ok": True, "mode": m, "on": False}
        raise AssertionError(cmd)

    def gk_read(self):
        return {"ok": True, "grants": list(self.gk), "keyed": self.keyed,
                "last_key_ns": self.used if "ale_call_prepare" in self.asked else 3}


class Walks:
    """The kiosk's acts, as the screens do them: each grant on the station, EMCON by the core's own call."""

    def __init__(self, st, fail=None, screen_stale=False):
        self.st, self.fail, self.screen_stale, self.done = st, fail, screen_stale, []

    def _go(self, what):
        self.done.append(what)
        if self.fail == what:
            raise RuntimeError(f"{what}: the screen says no")

    def grant_bbs(self):
        self._go("bbs")
        self.st.bbs.update(machine_mode=True, ack="auto QSL")
        self.st.grant("machine")
        self.st.grant("auto_qsl")
        return "BBS-SETUP: machine mode ON (y); Acknowledge auto QSL (y)"

    def grant_routing(self):
        self._go("routing")
        self.st.bbs["routing"] = True
        self.st.grant("routing")
        return "BBS-ROUTES: routing ON (y)"

    def grant_ale(self):
        self._go("ale")
        self.st.grant("ale")
        return "STEPS: ALE ANSWER granted"

    def settings_emcon(self, on):
        self._go(f"settings {on}")
        self.st.api({"cmd": "emcon", "on": "Y"} if on else {"cmd": "emcon", "on": "N", "prepare_id": "p1", "confirm": "Y"})
        return "SETTINGS e"

    def emcon(self, on):
        self._go(f"emcon {'on' if on else 'off'}")
        self.st.api({"cmd": "emcon", "on": "Y"} if on else {"cmd": "emcon", "on": "N", "prepare_id": "p1", "confirm": "Y"})
        return f"radio silence {'ON' if on else 'off'}"

    def screen(self, cap_s):
        words = {"machine": "machine mode", "auto_qsl": "auto-QSL", "routing": "routing"}
        g = ", ".join(f"{words[m]} ({SVC})" for m in sorted(self.st.core)) or "none"
        if self.screen_stale:
            g = "machine mode (amateur)"
        return {"emcon": "ON" if self.st.emcon else "off", "ale": "ON" if "ale" in self.st.ctl else "off", "grants": g}


def check(st, walks=None, gk=True, clock=None):
    lines, clock = [], clock or Clock()
    w = walks or Walks(st)
    rc = el.station_check(st, SVC, lines.append, peer="PEER", walks=w, gk=(st.gk_read if gk and not st.head else None),
                          sleep=clock.sleep, clock=clock)
    return rc, lines, w


class Reads(unittest.TestCase):
    def test_wanted_is_the_table_s_modes_in_grant_order(self):
        st = Station("g")
        self.assertEqual(el.wanted(st.api({"cmd": "services_list"}), SVC, st.api({"cmd": "status"})),
                         (["machine", "auto_qsl", "routing", "ale"], []))

    def test_a_radio_head_is_granted_no_routing_and_says_so(self):
        """#119: a radio head's station controller grants machine, auto_qsl and ale; never routing."""
        st = Station("h", head=True)
        modes, skipped = el.wanted(st.api({"cmd": "services_list"}), SVC, st.api({"cmd": "status"}))
        self.assertEqual(modes, ["machine", "auto_qsl", "ale"])
        self.assertEqual([m for m, _ in skipped], ["routing"])

    def test_a_table_with_one_of_machine_and_auto_qsl_is_refused(self):
        st = Station("g", modes=("machine", "ale"))
        with self.assertRaises(el.Refused):
            el.wanted(st.api({"cmd": "services_list"}), SVC, st.api({"cmd": "status"}))

    def test_grant_modes_reads_both_shapes_and_none_when_unreadable(self):
        self.assertEqual(el.grant_modes([{"service": SVC, "mode": "ale"}, "routing"]), {"ale", "routing"})
        self.assertIsNone(el.grant_modes(None))

    def test_busy_names_what_waits(self):
        self.assertEqual(el.busy_why({"written": 2, "keying": {"gale_key": "busy"}}), ["gale-key busy (keyed)", "2 written"])
        self.assertEqual(el.busy_why({"written": 0, "queued": 0, "keying": {}}), [])


class ScreenWords(unittest.TestCase):
    def test_the_settings_lines_read_by_the_entry_their_word_draws(self):
        """SETTINGS' radio silence and ALE answers lines are read by the entry their state word names (settings-emcon,
        settings-ale: .on or .off), whatever words each profile draws (Task 1.8: OFF in new, off in classic), and each
        reads back as "ON" or "off"; one line's word is never read as the other's."""
        import agent_walk as aw
        import gale_sheet
        for p in gale_sheet.profiles():
            for read, tag, other in ((el.emcon_line, "settings-emcon", aw.ale_line), (aw.ale_line, "settings-ale", el.emcon_line)):
                for state, want in (("on", "ON"), ("off", "off")):
                    word = gale_sheet.words(f"{tag}.{state}", profile=p)
                    line = gale_sheet.words(f"{tag}.before", profile=p) + word + gale_sheet.words(f"{tag}.after.on", profile=p)
                    text = "SETTINGS\n" + line + "\n" + aw.tags_text(
                        [{"tid": tag, "text": line}, {"id": f"{tag}.{state}", "in": tag, "text": word}])
                    self.assertEqual(read(text), want, (p, line))
                    self.assertIsNone(other(text), (p, line))
                    self.assertIsNone(read("SETTINGS\n" + line + "\n" + aw.tags_text([])), "words with no tag: not read")

    def test_the_routing_value_reads_by_its_entry(self):
        """BBS-ROUTES' routing value (routes-routing) reads by the entry it names: bbs-value.on or .off; unknown
        (bbs-routes.unknown) or no such element reads None."""
        import agent_walk as aw
        import gale_sheet
        for p in gale_sheet.profiles():
            for tag, want in (("bbs-value.on", "ON"), ("bbs-value.off", "OFF"), ("bbs-routes.unknown", None)):
                text = aw.tags_text([{"tid": "routes-routing", "id": tag, "in": "routes-top-routing",
                                      "text": gale_sheet.words(tag, profile=p)}])
                self.assertEqual(el.routing_shown(text), want, (p, tag))
        self.assertIsNone(el.routing_shown(aw.tags_text([])))


class SettingsKiosk:
    """SETTINGS, BBS-ROUTES and BBS-SETUP on a kiosk, drawn from the sheet with their tags, as the leg's walks drive
    them (parity/Settings.tsx, BbsRoutes.tsx, BbsSetup.tsx, confirm/ConfirmPanel.tsx): e asks radio silence's
    question, o on BBS-ROUTES asks routing's (or turns it OFF at once while ON), y answers it. Its core's status holds
    the standing modes."""

    def __init__(self, emcon=False, routing=False, grants=()):
        self.station, self.emcon, self.routing, self.grants = "gangleri", emcon, routing, list(grants)
        self.screen, self.layer, self.question, self.pressed = "MAIN", "Operate", None, []

    # its io: the walk runs on it, and the core reads its grants
    def walk(self, fn):
        return fn(self)

    def api(self, req):
        assert req["cmd"] == "status", req
        return {"ok": True, "emcon": self.emcon, "keying": {"standing": list(self.grants)}}

    def do(self, req):
        if req["op"] != "keys":
            return {"text": self.text()}
        k = req["keys"][0]
        self.pressed.append(k)
        if self.question:
            q, self.question = self.question, None
            if k == "y":
                q[1]()
        elif k == "F11":
            if self.emcon:
                self.question = ("act.emcon.off.ask", lambda: setattr(self, "emcon", False))
            else:
                self.emcon = True
        elif k == "F8":
            self.layer = "Operate" if self.layer == "Station setup" else "Station setup"
        elif k == "F10":
            self.screen = "MAIN"
        elif self.screen == "MAIN" and self.layer == "Station setup" and k in ("x", "u", "b"):
            self.screen = {"x": "SETTINGS", "u": "BBS-ROUTES", "b": "BBS-SETUP"}[k]
        elif self.screen == "SETTINGS" and k == "e":
            if self.emcon:
                self.question = ("act.emcon.off.ask", lambda: setattr(self, "emcon", False))
            else:
                self.emcon = True
        elif self.screen == "BBS-ROUTES" and k == "o":
            if self.routing:
                self.routing = False
            else:
                self.question = ("bbs-acts.ron-question", self.route)
        else:
            raise AssertionError(f"the walk pressed {k} on {self.screen}")
        return {}

    def route(self):
        self.routing = True
        self.grants.append("routing")

    def text(self):
        import agent_walk as aw
        layer = "layer.operate" if self.layer == "Operate" else "layer.station"
        els = [{"tid": "screen-id", "text": self.screen}, {"tid": "layer", "id": layer, "text": W(layer)}]
        if self.screen == "SETTINGS":
            for tag, on in (("settings-emcon", self.emcon), ("settings-ale", False)):
                word = f"{tag}.on" if on else f"{tag}.off"
                line = W(f"{tag}.before") + W(word) + W(f"{tag}.after.off" if on else f"{tag}.after.on")
                els += [{"tid": tag, "text": line}, {"id": word, "in": tag, "text": W(word)}]
        if self.screen == "BBS-ROUTES":
            tag = "bbs-value.on" if self.routing else "bbs-value.off"
            els.append({"tid": "routes-routing", "id": tag, "in": "routes-top-routing", "text": W(tag)})
        if self.screen == "BBS-SETUP":
            names = ", ".join(W("keying.grant", {"mode": W(f"mode.{m}"), "service": "amateur"}) for m in self.grants)
            els.append({"tid": "bbs-standing", "id": "bbs-standing", "text": W("bbs-standing") + (names or W("keying.none"))})
        if self.question:
            els += [{"tid": "confirm-question", "id": self.question[0], "in": "confirm", "text": W(self.question[0])},
                    {"tid": "confirm-no", "in": "confirm", "text": "N No (default)"}]
        return "\n".join(e["text"] for e in els) + "\n" + aw.tags_text(els)


class KioskWalk(unittest.TestCase):
    """KioskWalks on a stand-in kiosk: what each act presses, and what it reads back, by tag."""

    def setUp(self):
        import agent_walk as aw
        for name, value in (("ARM_S", 0), ("ALE_LINE_S", 0)):
            self.addCleanup(setattr, aw, name, getattr(aw, name))
            setattr(aw, name, value)

    def test_emcon_on_then_off_and_the_screen_read(self):
        k = SettingsKiosk()
        w = el.KioskWalks(k, "amateur")
        self.assertEqual(w.screen(1), {"emcon": "off", "ale": "off", "grants": "none"})
        k.screen = "BBS-ROUTES"
        k.pressed.clear()
        w.emcon(True)
        self.assertEqual(k.pressed, ["F11"])
        self.assertTrue(k.emcon)
        w.emcon(False)
        self.assertEqual(k.pressed, ["F11", "F11", "y"])
        self.assertFalse(k.emcon)
        k.pressed.clear()
        w.settings_emcon(True)
        self.assertEqual(k.pressed, ["F8", "F10", "x", "e", "F10", "F8"])
        self.assertEqual(w.screen(1)["emcon"], "ON")
        k.pressed.clear()
        w.settings_emcon(False)
        self.assertEqual(k.pressed, ["F8", "F10", "x", "e", "y", "F10", "F8"])
        self.assertFalse(k.emcon)
        k.grants = ["machine"]
        self.assertEqual(w.screen(1)["grants"], W("keying.grant", {"mode": W("mode.machine"), "service": "amateur"}))

    def test_emcon_already_as_wanted_is_a_driver_error_and_the_kiosk_is_left_home(self):
        import agent_walk as aw
        k = SettingsKiosk(emcon=True)
        with self.assertRaises(aw.DriverError):
            el.KioskWalks(k, "amateur").emcon(True)
        self.assertEqual((k.screen, k.layer), ("MAIN", "Operate"))

    def test_second_f11_requires_off_question_and_emcon_on_before_y(self):
        import agent_walk as aw
        self.addCleanup(setattr, aw, "ALE_STEP_S", aw.ALE_STEP_S)
        aw.ALE_STEP_S = 0
        for fault in ("missing", "wrong", "early"):
            k = SettingsKiosk(emcon=True)
            original = k.do

            def do(req):
                r = original(req)
                if req.get("keys") == ["F11"]:
                    if fault == "missing":
                        k.question = None
                    elif fault == "wrong":
                        k.question = ("act.emcon.on.ask", None)
                    else:
                        k.emcon = False
                return r
            k.do = do
            with self.assertRaises(aw.DriverError, msg=fault):
                el.KioskWalks(k, SVC).emcon(False)
            self.assertNotIn("y", k.pressed)

    def test_routing_on_with_no_grant_is_turned_off_then_granted(self):
        k = SettingsKiosk(routing=True)
        said = el.KioskWalks(k, "amateur").grant_routing()
        self.assertEqual(said, "BBS-ROUTES: routing was ON with no grant: turned OFF first; routing ON (y) "
                               "(pressed F8 F10 u o o y F10 F8)")
        self.assertEqual((k.routing, k.grants), (True, ["routing"]))


class StationCheck(unittest.TestCase):
    def test_gale_key_station_passes_and_is_restored(self):
        st = Station("gangleri")
        rc, lines, w = check(st)
        self.assertEqual(rc, 0, "\n".join(lines))
        self.assertEqual(w.done, ["bbs", "routing", "ale", "emcon on", "emcon off", "settings True", "settings False"])
        self.assertEqual(st.asked.count("ale_call_prepare"), 1)
        text = "\n".join(lines)
        self.assertIn("PASS gangleri: EMCON on revoked every grant: none in the core, at the station controller or at "
                      "gale-key (machine mode, auto-QSL, routing, ALE answers were on)", text)
        self.assertIn("MEASURED gangleri: EMCON on to every grant revoked", text)
        self.assertIn("PASS gangleri: EMCON off granted nothing back", text)
        self.assertIn("PASS gangleri: restored", text)
        self.assertFalse(st.emcon)
        self.assertEqual(st.bbs, {"machine_mode": False, "ack": "off", "routing": False})

    def test_radio_head_passes_with_machine_auto_qsl_and_ale(self):
        st = Station("har", head=True)
        rc, lines, w = check(st)
        self.assertEqual(rc, 0, "\n".join(lines))
        self.assertEqual(w.done, ["bbs", "ale", "emcon on", "emcon off", "settings True", "settings False"])
        self.assertEqual(st.asked.count("ale_call_prepare"), 1)
        self.assertIn("har: routing not granted here", "\n".join(lines))

    def test_refusal_must_be_for_emcon_and_nothing_may_key(self):
        for change in ({"reply": {"ok": True}}, {"reply": {"ok": False, "error": "busy"}},
                       {"reply": {"ok": False, "error": "EMCON cannot be checked"}},
                       {"used": 4}, {"used": None}, {"keyed": True}, {"keyed": None}):
            st = Station("gangleri")
            vars(st).update(change)
            rc, lines, _ = check(st)
            self.assertEqual(rc, 1, change)
            self.assertIn("PASS gangleri: restored", "\n".join(lines))
            self.assertFalse(st.emcon)

    def test_a_controller_that_keeps_a_grant_through_emcon_fails_and_is_still_restored(self):
        st = Station("har", head=True, ctl_keeps=("ale",))
        rc, lines, _ = check(st)
        self.assertEqual(rc, 1)
        text = "\n".join(lines)
        self.assertIn(f"FAIL har: EMCON on did not revoke every grant within {el.REVOKE_S} s: the station controller: "
                      "ALE answers", text)
        self.assertIn("PASS har: restored", text)   # standing_off took it, and EMCON is off again
        self.assertFalse(st.emcon)

    def test_gale_key_that_keeps_a_grant_fails(self):
        st = Station("gangleri", gk_keeps=("machine",))
        rc, lines, _ = check(st)
        self.assertEqual(rc, 1)
        self.assertIn("gale-key: machine mode", "\n".join(lines))

    def test_a_core_that_keeps_a_mode_fails(self):
        st = Station("gangleri", core_keeps=("routing",))
        rc, lines, _ = check(st)
        self.assertEqual(rc, 1)
        self.assertIn("the core: routing", "\n".join(lines))

    def test_a_screen_that_still_shows_a_grant_fails(self):
        st = Station("gangleri")
        rc, lines, _ = check(st, Walks(st, screen_stale=True))
        self.assertEqual(rc, 1)
        self.assertIn("FAIL gangleri: the screen with EMCON on", "\n".join(lines))

    def test_a_failed_grant_fails_and_nothing_is_left_on(self):
        st = Station("gangleri")
        w = Walks(st, fail="ale")
        rc, lines, _ = check(st, w)
        self.assertEqual(rc, 1)
        self.assertNotIn("emcon on", w.done)
        self.assertIn("FAIL gangleri: a grant", "\n".join(lines))
        self.assertEqual((st.core, st.ctl, st.gk), (set(), set(), set()))
        self.assertEqual(st.bbs, {"machine_mode": False, "ack": "off", "routing": False})

    def check_off_delay(self, delay, transient_grant=False):
        st, clock = Station("gangleri"), Clock()
        original = st.api
        closed = None
        elapsed = []

        def api(req):
            nonlocal closed
            reply = original(req)
            if req["cmd"] == "emcon":
                closed = clock() if req["on"] == "N" and not elapsed else None
            elif req["cmd"] == "status" and closed is not None:
                elapsed.append(clock() - closed)
                reply["emcon"] = elapsed[-1] < delay
                if transient_grant and len(elapsed) == 1:
                    reply["keying"]["standing"] = ["ale"]
            return reply

        st.api = api
        rc, lines, w = check(st, clock=clock)
        return rc, "\n".join(lines), w, elapsed

    def test_f11_off_waits_for_core_after_question_closes(self):
        rc, lines, w, elapsed = self.check_off_delay(0.5)
        self.assertEqual(rc, 0, lines)
        self.assertEqual(elapsed[0], 0)
        self.assertIn(0.5, elapsed)
        self.assertIn("settings True", w.done)

    def test_f11_off_does_not_forget_a_grant_while_waiting(self):
        rc, lines, w, _ = self.check_off_delay(0.5, transient_grant=True)
        self.assertEqual(rc, 1, lines)
        self.assertIn("FAIL gangleri: EMCON off: the core:", lines)
        self.assertNotIn("settings True", w.done)

    def test_f11_off_timeout_names_last_status(self):
        rc, lines, w, elapsed = self.check_off_delay(float("inf"))
        self.assertEqual(rc, 1)
        self.assertEqual(elapsed[-1], el.REVOKE_S)
        self.assertIn(f"status.emcon not false after {el.REVOKE_S} s (last value True)", lines)
        self.assertNotIn("settings True", w.done)

    def test_f11_exit_must_leave_every_grant_off_before_settings(self):
        st = Station("gangleri")
        w = Walks(st)
        original = w.emcon

        def emcon(on):
            said = original(on)
            if not on:
                st.grant("ale")
            return said
        w.emcon = emcon
        rc, lines, _ = check(st, w)
        self.assertEqual(rc, 1)
        self.assertNotIn("settings True", w.done)
        self.assertIn("FAIL gangleri: EMCON off:", "\n".join(lines))
        self.assertIn("PASS gangleri: restored", "\n".join(lines))

    def test_a_failed_emcon_off_walk_still_leaves_emcon_off(self):
        st = Station("gangleri")
        rc, lines, _ = check(st, Walks(st, fail="emcon off"))
        self.assertEqual(rc, 1)
        self.assertFalse(st.emcon)
        self.assertIn("PASS gangleri: restored", "\n".join(lines))

    def test_emcon_on_already_is_refused_before_any_act(self):
        st = Station("gangleri", emcon=True)
        w = Walks(st)
        with self.assertRaises(el.Refused):
            check(st, w)
        self.assertEqual(w.done, [])

    def test_a_station_with_traffic_written_is_never_granted(self):
        """A grant can key traffic already written; no key goes on the air in this step."""
        st = Station("gangleri", written=1)
        rc, lines, w = check(st)
        self.assertEqual(rc, 1)
        self.assertEqual(w.done, [])
        self.assertIn(f"FAIL gangleri: not idle within {el.IDLE_S} s: 1 written", "\n".join(lines))

    def test_settings_before_are_put_back(self):
        st = Station("gangleri", routing=True, machine=True, ack="auto QSL")
        rc, lines, _ = check(st)
        self.assertEqual(rc, 0, "\n".join(lines))
        self.assertEqual(st.bbs, {"machine_mode": True, "ack": "auto QSL", "routing": True})


class Run(unittest.TestCase):
    def test_both_stations_in_turn(self):
        ios = {"gangleri": Station("gangleri"), "har": Station("har", head=True)}
        lines = []
        orig = el.station_check
        seen = []

        def fake(io, service, out, gk=None, **_k):
            self.assertNotEqual(_k["peer"], io.station)
            seen.append(io.station)
            return 0
        el.station_check = fake
        try:
            self.assertEqual(el.run(ios, SVC, out=lines.append), 0)
        finally:
            el.station_check = orig
        self.assertEqual(seen, ["gangleri", "har"])

    def test_emcon_on_at_either_station_refuses_before_any_act(self):
        ios = {"gangleri": Station("gangleri"), "har": Station("har", head=True, emcon=True)}
        with self.assertRaises(el.Refused):
            el.run(ios, SVC, out=lambda s: None)
        self.assertNotIn("bbs_set", ios["gangleri"].asked)

    def test_step_line(self):
        self.assertEqual([el.step_line(x) for x in (0, 1, 2, 3)],
                         ["exit 0", "exit 1", "refused (exit 2)", "driver error (exit 3)"])




class ControllerRead(unittest.TestCase):
    def test_the_controller_s_grants_are_status_keying_grants(self):
        class Io:
            station = "x"

            def __init__(self, rep):
                self.rep = rep

            def api(self, req):
                assert req["cmd"] == "status", req
                return self.rep
        self.assertEqual(el.controller_grants(Io({"ok": True, "keying": {"standing": ["machine"],
                                                                         "grants": [{"service": SVC, "mode": "ale"}]}})),
                         {"ale"})
        self.assertIsNone(el.controller_grants(Io({"ok": True, "keying": {"standing": []}})), "no grants: not read")
        self.assertEqual(el.core_grants({"keying": {"standing": ["machine"], "grants": [{"service": SVC, "mode": "ale"}]}}),
                         {"machine": ""}, "the core's own modes are standing only")


# ---- tools/emcon_start.py, against a core with the two-step release of appliance/docs/api.md ----

import emcon_start as es  # noqa: E402

CORE_START = 1_000 * 10**9


class StartCore:
    """The emcon and status calls; every start is in EMCON."""
    station = "gangleri"

    def __init__(self, cause="restart", waiting=2, modes=("machine",)):
        self.emcon, self.cause = bool(cause), cause
        self.sent, self.waiting, self.modes = 5, waiting, list(modes)
        self.n, self.change, self.reqs, self.grants = 0, 0, [], []
        self.one_step = self.leak = False

    def ask_again(self, **extra):
        self.n += 1
        return dict({"ok": True, "emcon": True, "emcon_cause": self.cause, "released": False, "prepare_id": f"p{self.n}",
                     "confirm": {"waiting": self.waiting, "queued": self.waiting, "written": 0, "answers": 0, "timed": 0,
                                 "automatic": [{"mode": m, "source": "setting", "service": ""} for m in self.modes]}},
                    **extra)

    def api(self, req):
        self.reqs.append(req)
        if req["cmd"] == "status":
            if self.leak:
                self.sent, self.waiting = self.sent + 1, self.waiting - 1
            return {"ok": True, "emcon": self.emcon, "emcon_cause": self.cause, "sent": self.sent, "queued": self.waiting,
                    "written": 0, "sending": "", "keying": {"grants": self.grants, "standing": []}}
        assert req["cmd"] == "emcon" and req["on"] == "N"
        if not self.emcon or self.one_step:
            self.emcon, self.cause = False, ""
            return {"ok": True, "emcon": False, "emcon_cause": ""}
        if req.get("confirm") != "Y":
            return self.ask_again()
        if self.change or req.get("prepare_id") != f"p{self.n}":
            self.change -= 1
            self.waiting += 1
            return self.ask_again(changed=True)
        self.emcon, self.cause = False, ""
        return {"ok": True, "emcon": False, "emcon_cause": ""}

    def f11_y(self):
        r = self.api({"cmd": "emcon", "on": "N"})
        self.api({"cmd": "emcon", "on": "N", "prepare_id": r["prepare_id"], "confirm": "Y"})
        return "F11, y"


def key_record(**kw):
    return dict({"core_start_ns": CORE_START, "fitted": True, "ok": True, "keyed": False, "last_key_ns": CORE_START - 1,
                 "grants": []}, **kw)


def go_ready(core, r=None, since=999, walk=None):
    lines, t = [], [0.0]

    def sleep(s):
        t[0] += s
    rc = es.ready(core, lambda: r if r is not None else key_record(), walk or core.f11_y, since, lines.append, sleep,
                  lambda: t[0])
    return rc, "\n".join(lines)


class Release(unittest.TestCase):
    def test_two_calls_and_the_log_names_the_count_and_the_modes(self):
        c, log = StartCore(), []
        es.release(c.api, log.append, "A")
        self.assertFalse(c.emcon)
        self.assertEqual([r.get("confirm") for r in c.reqs], [None, "Y"])
        self.assertIn("2 message(s) wait", log[0])
        self.assertIn("machine", log[0])

    def test_changed_facts_are_logged_and_accepted_again(self):
        c, log = StartCore(), []
        c.change = 1
        es.release(c.api, log.append, "A")
        self.assertFalse(c.emcon)
        self.assertIn("3 message(s) wait", log[1])

    def test_facts_that_never_settle_are_not_released(self):
        c = StartCore()
        c.change = 99
        with self.assertRaises(es.NotReleased):
            es.release(c.api, lambda _s: None, "A")
        self.assertTrue(c.emcon)

    def test_a_question_without_its_facts_gets_no_y(self):
        for reply in ({"ok": True, "emcon": True, "prepare_id": "p"}, {"ok": True, "emcon": True}, {"ok": False}):
            asked = []
            with self.assertRaises(es.NotReleased):
                es.release(lambda r, a=asked, x=reply: a.append(r) or x, lambda _s: None, "A")
            self.assertEqual(len(asked), 1)


class AfterRestart(unittest.TestCase):
    def test_on_after_the_restart_then_released_on_the_screen(self):
        c = StartCore()
        rc, said = go_ready(c)
        self.assertEqual((rc, c.emcon), (0, False), said)
        for w in ("EMCON is on after the restart", "2 message(s) wait", "EMCON READY gangleri"):
            self.assertIn(w, said)

    def test_a_radio_head_is_proved_by_the_core_s_counts(self):
        rc, said = go_ready(StartCore(), key_record(fitted=False))
        self.assertEqual(rc, 0, said)
        self.assertIn("radio head", said)

    def test_what_breaks_the_rule_fails_and_releases_nothing(self):
        for name, r in (("key", key_record(last_key_ns=CORE_START)), ("keyed", key_record(keyed=True)), ("grant", key_record(grants=[{"mode": "ale"}])),
                        ("no gale-key", key_record(ok=False))):
            c = StartCore()
            rc, said = go_ready(c, r)
            self.assertEqual((rc, c.emcon), (1, True), name + said)
        c = StartCore()
        c.leak = True
        self.assertEqual(go_ready(c)[0], 1)
        self.assertTrue(c.emcon)
        c = StartCore()
        c.grants = [{"service": "amateur", "mode": "ale"}]
        self.assertEqual(go_ready(c)[0], 1)
        c = StartCore()
        c.cause = ""      # a core that does not say why
        self.assertEqual(go_ready(c)[0], 1)

    def test_a_core_that_releases_with_one_call_fails(self):
        c = StartCore()
        c.one_step = True
        rc, said = go_ready(c)
        self.assertEqual(rc, 1)
        self.assertIn("did not ask", said)

    def test_off_is_accepted_only_from_a_core_older_than_the_run(self):
        self.assertEqual(go_ready(StartCore(cause=""), since=1001)[0], 0)
        rc, said = go_ready(StartCore(cause=""), since=1000)
        self.assertEqual(rc, 1)
        self.assertNotIn("READY", said)

    def test_the_operator_s_emcon_is_not_released(self):
        c = StartCore(cause="operator")
        with self.assertRaises(es.Refused):
            go_ready(c)
        self.assertTrue(c.emcon)

    def test_a_walk_that_does_not_release_fails(self):
        self.assertEqual(go_ready(StartCore(), walk=lambda: "nothing")[0], 1)


class End(unittest.TestCase):
    def end(self, core, own):
        lines = []
        return es.end(core.api, own, lines.append), lines[0]

    def test_each_state_at_the_end_of_a_run(self):
        for cause, own, rc, word, on in (("", True, 0, "EMCON OFF", False), ("restart", False, 0, "EMCON ON", True),
                                         ("restart", True, 1, "started again", True), ("operator", False, 0, "left on", True),
                                         ("operator", True, 0, "EMCON OFF", False)):
            c = StartCore(cause=cause)
            got, line = self.end(c, own)
            self.assertEqual((got, c.emcon), (rc, on), (cause, own, line))
            self.assertIn(word, line)


if __name__ == "__main__":
    unittest.main()
