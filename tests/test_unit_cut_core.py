#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""EMCON in the middle of a frame on a radio head, with the real message core (mARScom-station#178;
docs/station-controller.md, "EMCON on a radio head").

  GALE_REHEARSE_CORE=... GALE_CHAIN_MODEM=... GALE_CHAIN_WEB=... DRAWS_PI_BIN=... python3 tests/test_unit_cut_core.py

Real: appliance-core, gale-rx with its cut order and its watch, ale-link, and the Pi's own draws-send, draws-txwav and
draws-ptt. Station B of the T1 stand (tests/rt_stand.py) is the radio head. No part of this file answers in the place
of the core: F11 is the core's own "emcon" command, and the core hangs (SIGSTOP) or dies (SIGKILL) for real.
Simulated: ssh (an order for the Pi runs on this host), the PTT pin (pinctrl, which logs each change), sox, aplay (it
lasts as long as the sound), the tune, and the air between the stations. No radio and no Pi.

It uses T1's fixed ports, under T1's lock. A missing program is a failure under the harness (HARNESS_UNIT_DIR), and a
skip that unittest counts elsewhere. Each time in the log is from the act to the first PTT off of the pin after it.
THE TIMES ARE WITHOUT THE NETWORK TO THE PI: ssh is simulated, so a real station adds its time for one order."""
import getpass
import json
import os
import re
import shutil
import subprocess
import sys
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(REPO, "tools"))
sys.path.insert(0, HERE)

import gale_rx  # noqa: E402

PI_PROGRAMS = ("draws-send", "draws-txwav", "draws-ptt")
# The limit from the act to PTT off: 1.0 + 0.5 + 1.0 s, by the program's own rule at the time of this test.
# - 1.0 s: EMCON is asked this often while a frame is out (tools/gale_rx.py UNIT_CUT_EVERY_S).
# - 0.5 s: a core that gives no answer in this time counts as EMCON (tools/gale_rx.py CORE_STATUS_TIMEOUT_S).
# - 1.0 s: the allowance for the one order to the Pi, whose first act is PTT off. An order with no answer in this time
#   gets a second one beside it (tools/radio_head.py CUT_HEDGE_S).
# A plain number on purpose: a constant of the program that is made longer must not make this test softer.
# F11 has the same limit: a core that is busy with F11 itself can give no answer in that time, and the controller's
# question (emcon_refusal) then cuts with that cause. So F11 may name either cause; a core that is away only the one.
CUT_LIMIT_S = 2.5
F11_CAUSES = (gale_rx.UNIT_CUT_ON, gale_rx.UNIT_CUT_UNKNOWN)
AWAY_CAUSES = (gale_rx.UNIT_CUT_UNKNOWN,)
QUIET_S = 12  # nothing may key for this long after a cut
RESULT_S = 30  # the core shows a message's result this soon after PTT off
TEXT = " ".join(["TEST"] * 60)  # 299 characters at 75 bit/s: most of a minute, so a cut comes clearly before the end

# The Pi's side of ssh, put before the stand's own fake (which keeps the tune and the DUMMY LOAD gate).
PI_SSH = r'''a = sys.argv[1:]
cmd = a[-1] if a else ""
kind = cmd.split("\n", 1)[0]
if "-O" not in a and (kind in ("# gale-rx cut", "# gale-rx watch") or cmd.startswith("cd ")):
    conf = os.environ["RT_PI_ENV"]
    pi = os.path.dirname(conf)
    with open(os.path.join(pi, "orders.log"), "a") as f:
        f.write(json.dumps({"order": kind if kind.startswith("#") else "send", "at": time.time()}) + "\n")
    env = dict(os.environ, DRAWS_ENV=conf, DRAWS_TXPLAY_SOCK=os.path.join(pi, "none.sock"),
               TMPDIR=os.path.join(pi, "tmp"), PATH=os.path.join(pi, "shims") + ":" + os.environ["PATH"])
    run = ["bash", "-c", cmd.replace("/etc/draws-station/station.env", conf)]
    if not kind.startswith("#"):
        run = ["setsid", "-w"] + run  # sshd gives each order a session of its own
    os.execvpe(run[0], run, env)
'''
PINCTRL = r'''#!/bin/bash
d="$(dirname "$DRAWS_ENV")"
if [ "$1" = set ]; then
    if [ "$4" = dh ]; then echo hi >"$d/pin"; else echo lo >"$d/pin"; fi
    echo "$4 $EPOCHREALTIME" >>"$d/ptt.log"
else echo "12: op -- pd | $(cat "$d/pin" 2>/dev/null || echo lo) // GPIO12 = output"; fi
'''
SOX = '#!/bin/sh\ncp "$2" "${11}"\n'
SOXI = '''#!/usr/bin/env python3
import sys, wave
with wave.open(sys.argv[-1], "rb") as w:
    print("%.6f" % (w.getnframes() / w.getframerate()))
'''
APLAY = r'''#!/usr/bin/env python3
import os, shutil, sys, time, wave
wav = sys.argv[-1]
with wave.open(wav, "rb") as w:
    seconds = w.getnframes() / w.getframerate()
with open(os.path.join(os.path.dirname(os.environ["DRAWS_ENV"]), "aplay.log"), "a") as f:
    f.write("%.3f\n" % seconds)
spool, n = os.environ["RT_AIR_SPOOL"], time.time_ns()
dial = open(os.environ["RT_PI_DIAL"]).read().strip()
shutil.copyfile(wav, os.path.join(spool, ".%d.wav" % n))
os.replace(os.path.join(spool, ".%d.wav" % n), os.path.join(spool, "%d-%s.wav" % (n, dial)))
time.sleep(seconds)
'''


def pi_programs():
    return os.environ.get("DRAWS_PI_BIN") or os.path.join(os.path.dirname(REPO), "station-core", "P", "stations",
                                                          "draws-pi", "bin")


def io_pressure():
    """How long the work of this host waits for the disk: the kernel's own line."""
    try:
        with open("/proc/pressure/io") as f:
            return f.readline().strip()
    except OSError as e:
        return f"not known ({type(e).__name__})"


class RealCore(unittest.TestCase):
    """F11, a core that hangs and a core that dies, each in the middle of a frame that the radio head transmits."""

    @classmethod
    def missing(cls, why):
        if os.environ.get("HARNESS_UNIT_DIR"):
            raise AssertionError(f"{why}: F11 on a radio head is not proven")
        raise unittest.SkipTest(why)

    @classmethod
    def setUpClass(cls):
        for name in ("GALE_CHAIN_MODEM", "GALE_CHAIN_WEB"):
            if not os.path.isdir(os.environ.get(name) or ""):
                cls.missing(f"{name} names no folder")
        from test_setup_never_keys import core_binary
        core = core_binary()
        if not os.access(core, os.X_OK):
            cls.missing(f"no appliance-core at {core} (GALE_REHEARSE_CORE)")
        for name in PI_PROGRAMS:
            if not os.access(os.path.join(pi_programs(), name), os.X_OK):
                cls.missing(f"no {name} in {pi_programs()} (DRAWS_PI_BIN)")
        import agent_walk
        import rt_stand
        cls.rt = rt_stand
        cls.enterClassContext(agent_walk.t1_ports_lock())
        cls.stand = rt_stand.Stand(core, os.environ["GALE_CHAIN_MODEM"], os.environ["GALE_CHAIN_WEB"], groundzero=True)
        cls.addClassCleanup(cls.stand.close)
        cls.a, cls.b = cls.stand.st
        cls.b.build_pi = cls.real_pi
        cls.stand.up()

    @classmethod
    def real_pi(cls):
        """The radio head's Pi with its own programs: Station.build_pi, then these files in the place of its fakes."""
        b, write = cls.b, cls.rt.write
        type(b).build_pi(b)
        for sub in ("pi/shims", "pi/spool", "pi/tmp"):
            os.makedirs(b.p(sub), exist_ok=True)
        for name in ("draws-txwav", "draws-ptt"):
            shutil.copy(os.path.join(pi_programs(), name), b.p("pi/bin", name))
        shutil.copy(os.path.join(pi_programs(), "draws-send"), b.p("bin/draws-send"))
        for name, text in (("pinctrl", PINCTRL), ("sox", SOX), ("soxi", SOXI), ("aplay", APLAY)):
            write(b.p("pi/shims", name), text, 0o755)
        mark = "a = sys.argv[1:]\n"
        assert cls.rt.FAKE_PI_SSH.count(mark) == 1, "the stand's fake ssh has another form"
        write(b.p("bin/pi-ssh"), cls.rt.FAKE_PI_SSH.replace(mark, PI_SSH), 0o755)
        write(b.p("pi/upstream.env"), f"DRAWS_PI_HOST=stand@pi\nPI_TXWAV={b.p('pi/bin/draws-txwav')}\n"
                                      f"PI_TX_SPOOL={b.p('pi/spool')}\n", 0o644)
        with open(b.p("pi/station.env"), "a", encoding="utf-8") as f:
            f.write(f"DRAWS_LOCK={b.p('pi/tx.lock')}\nTX_ENABLE_RADIO={cls.rt.HEAD_RADIO}\n"
                    f"TX_ENABLE_HOST={gale_rx.gate_host()}\nTX_ENABLE_OWNER={getpass.getuser()}\n"
                    "PTT_GPIO_LEFT=12\nPTT_LEAD_MS=100\nPTT_TAIL_MS=50\nTX_MAX_SECONDS=120\n")

    # ---- the radio head and its core ----
    def ok(self, **req):
        r = self.b.api(**req)
        self.assertTrue(r.get("ok"), r)
        return r

    def pin(self, level, since=0.0):
        """The times of the pin's changes to level (dh: PTT on, dl: PTT off) after since."""
        try:
            with open(self.b.p("pi/ptt.log")) as f:
                rows = [x.split() for x in f.read().splitlines()]
        except OSError:
            return []
        return [float(x[1]) for x in rows if x[0] == level and float(x[1]) > since]

    def until(self, cond, seconds, what):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if cond():
                return
            time.sleep(0.02)
        self.fail(f"{what} did not come in {seconds} s{self.b.logs()}")

    def setUp(self):
        print(f"io pressure at the start: {io_pressure()}", flush=True)
        self.addCleanup(lambda: print(f"io pressure at the end: {io_pressure()}", flush=True))
        if self.ok(cmd="status")["emcon"]:
            self.release()
        for row in self.ok(cmd="queue", limit="100")["messages"]:
            if row["state"] in ("queued", "written"):
                self.take_back(row["id"])

    def state(self, msg):
        return self.ok(cmd="get", id=msg)["messages"][0]["state"]

    def take_back(self, msg):
        """Cancel a message that a case left. One that is with the transmitter gets RESULT_S for its result; then the
        core's refusal is the failure."""
        end = time.monotonic() + RESULT_S
        while True:
            r = self.b.api(cmd="cancel", id=msg)
            print(f"left by the case before: {msg}: cancel {r.get('ok')}, {r.get('error') or 'done'}", flush=True)
            if r.get("ok") or self.state(msg) not in ("queued", "written"):
                return
            self.assertLess(time.monotonic(), end, r)
            time.sleep(2)

    def release(self):
        """The operator's release of EMCON, by the core's two calls."""
        import emcon_start
        emcon_start.release(lambda req: self.b.api(**req), print, "b")

    def signal(self, name):
        subprocess.run(["systemctl", "--user", "kill", "--kill-whom=all", f"--signal={name}",
                        self.b.units.name(self.b.kind("core"))], check=True, timeout=60)

    def message(self):
        """A long message and the operator's y to it, on one connection."""
        self.before = self.sends()
        to = self.rt.address(self.a.s)
        msg = self.ok(cmd="compose_send", template="FREE_FORM", service=self.rt.SERVICE, routing=to, to=to,
                      text=TEXT, payload_mode="75L", transport="non-arq")["id"]
        self.msg = msg
        line = self.rt.Line(self.b.s["api"])
        try:
            end = time.monotonic() + 45
            p = line(cmd="key_prepare", msg_id=msg)
            while re.search(r"is (queued|sending),", p.get("error", "")) and time.monotonic() < end:
                time.sleep(0.3)
                p = line(cmd="key_prepare", msg_id=msg)
            self.assertTrue(p.get("ok"), p)
            time.sleep(1)  # the dialog's least time
            r = line(cmd="key_confirm", prepare_id=p["prepare_id"], confirm="Y")
        finally:
            line.close()
        self.assertTrue(r.get("ok"), r)

    def call(self):
        """The operator's ALE call to station A and the y. A has no ALE ANSWER grant, so it does not answer."""
        line = self.rt.Line(self.b.s["api"])
        try:
            p = line(cmd="ale_call_prepare", to=self.rt.address(self.a.s), service=self.rt.SERVICE,
                     channel=self.rt.park_channel(self.rt.SERVICE))
            self.assertTrue(p.get("ok"), p)
            time.sleep(1)
            r = line(cmd="ale_call_confirm", prepare_id=p["prepare_id"], confirm="Y")
        finally:
            line.close()
        self.assertTrue(r.get("ok"), r)
        return r

    def at_rest(self):
        """The radio head holds no claim, no link and no waiting send, so the next PTT on is the next order's."""
        def rest():
            st = self.b.ctl({"cmd": "status"})
            return not st["waiting"] and not st["linked"] and not any(x["claim"] for x in st["radios"])
        self.until(rest, 120, "the radio head at rest")
        # A core that started again connects to the controller's socket by itself, later. Its services_list gives
        # voice_clip_max_bytes only when the operator's sender is bound; before that it refuses the operator's y.
        self.until(lambda: any(x["service"] == self.rt.SERVICE and x.get("voice_clip_max_bytes")
                               for x in self.ok(cmd="services_list")["services"]), 60, "the core's sender bound")

    def on_air(self, order, moment):
        """The order is given, PTT is on, and has been on for a moment. Returns the time of PTT on."""
        self.at_rest()
        t0 = time.time()
        order()
        self.until(lambda: self.pin("dh", t0), 90, "PTT on")
        on = self.pin("dh", t0)[0]
        time.sleep(moment)
        self.assertEqual(self.pin("dl", on), [], "the frame is still on the air")
        return on

    def cut(self, what, on, act, limit):
        """act() in the middle of the frame: PTT off within limit, and nothing keyed after it. Returns the time that
        PTT was on."""
        t0 = time.time()
        act()
        self.until(lambda: self.pin("dl", t0), 130, "PTT off")
        off = self.pin("dl", t0)[0]
        print(f"{what} to ptt off: {(off - t0) * 1000:.0f} ms (limit {limit * 1000:.0f} ms); PTT was on "
              f"{off - on:.2f} s", flush=True)
        self.assertLess(off - t0, limit, what)
        self.nothing_keys(off, what)
        return off - on

    def nothing_keys(self, since, why, seconds=QUIET_S):
        time.sleep(seconds)
        self.assertEqual(self.pin("dh", since), [], f"{why}: PTT on after the cut")
        with open(self.b.p("pi/pin")) as f:
            self.assertEqual(f.read().strip(), "lo")

    def sends(self):
        """The controller's own list of its sends: {its number: the entry}."""
        return {x["send"]: x for x in self.b.ctl({"cmd": "status"}).get("last") or [] if x.get("send") is not None}

    def last_why(self, causes):
        """The controller's own result of THIS message, one new entry, names the cut and its cause."""
        def new():
            return [x for n, x in self.sends().items() if n not in self.before]
        self.until(lambda: [x for x in new() if x.get("result") == "refused"], RESULT_S, "the controller's result")
        self.assertEqual(len(new()), 1, new())
        self.cause(new()[0]["why"], causes)

    def cause(self, why, causes):
        """The result says "cut on the air" and then one of these causes of the program."""
        named = [x for x in causes if f"cut on the air: {x}" in why]
        print(f"the cause that the controller names: {named or why}", flush=True)
        self.assertEqual(len(named), 1, why)

    def ale_frames_done(self):
        """The ends of the ALE frames in the controller's own log."""
        with open(self.b.p("priv/gale-rx.log")) as f:
            return [x for x in map(json.loads, f) if x.get("event") == "ale-frame-done"]

    def say_why_short(self, what, message, calls):
        """Print the controller's own result of a counter-proof that was cut short, before the case fails."""
        end, got = time.monotonic() + RESULT_S, []
        while time.monotonic() < end and not any(x.get("why") for x in got):
            try:
                got = ([x for n, x in self.sends().items() if n not in self.before] if message
                       else self.ale_frames_done()[calls:])
            except Exception as e:
                print(f"{what}: the controller's result could not be read ({type(e).__name__}: {e})", flush=True)
            time.sleep(0.2)
        for x in got:
            print(f"{what}: SHORT: the controller's result: {x.get('result', x.get('ok'))}: {x.get('why')}", flush=True)
        if not got:
            print(f"{what}: SHORT: the controller gives no result in {RESULT_S} s", flush=True)

    def failed(self):
        """The core that got the result shows the message that was cut as failed."""
        self.until(lambda: self.state(self.msg) == "failed", RESULT_S, f"{self.msg} shown as failed")
        print(f"the message that was cut: {self.msg} failed", flush=True)

    def whole(self, what, order, was_on):
        """The counter-proof: with EMCON off and the core there, the same order keys for its whole length."""
        self.at_rest()
        calls = len(self.ale_frames_done())
        t0 = time.time()
        order()
        self.until(lambda: self.pin("dh", t0), 90, "PTT on of the counter-proof")
        on = self.pin("dh", t0)[0]
        self.until(lambda: self.pin("dl", on), 130, "the end of the counter-proof")
        off = self.pin("dl", on)[0]
        with open(self.b.p("pi/aplay.log")) as f:
            sound = float(f.read().split()[-1])
        print(f"{what}: the same send after it keys {off - on:.2f} s for {sound:.2f} s of sound", flush=True)
        if off - on < sound:  # a failure, whatever the cause is; the cause is only printed
            self.say_why_short(what, order == self.message, calls)
        self.assertGreaterEqual(off - on, sound)
        self.assertLess(was_on, sound, "the cut came before the frame's own end")
        if order == self.message:
            self.until(lambda: self.state(self.msg) == "sent", RESULT_S, f"{self.msg} shown as sent")
            print(f"{what}: {self.msg} is shown as sent", flush=True)

    # ---- the cases ----
    def test_a_f11_in_the_middle_of_a_message(self):
        on = self.on_air(self.message, 2)
        was_on = self.cut("message: emcon", on, lambda: self.ok(cmd="emcon", on="Y"), CUT_LIMIT_S)
        self.last_why(F11_CAUSES)
        self.assertIs(self.ok(cmd="status")["emcon"], True)
        self.failed()
        t0 = time.time()
        self.release()
        self.nothing_keys(t0, "the release alone", 6)
        self.whole("message: emcon", self.message, was_on)

    def test_b_the_core_hangs_in_the_middle_of_a_message(self):
        on = self.on_air(self.message, 2)
        self.addCleanup(self.signal, "SIGCONT")  # the stand can always close
        was_on = self.cut("message: core stopped", on, lambda: self.signal("SIGSTOP"), CUT_LIMIT_S)
        self.last_why(AWAY_CAUSES)
        t0 = time.time()
        self.signal("SIGCONT")
        self.nothing_keys(t0, "the core goes on", 6)
        self.assertIs(self.ok(cmd="status")["emcon"], False)
        self.failed()
        self.whole("message: core stopped", self.message, was_on)

    def test_c_f11_in_the_middle_of_an_ale_call(self):
        before = len(self.ale_frames_done())
        on = self.on_air(self.call, 0.5)
        was_on = self.cut("ALE call: emcon", on, lambda: self.ok(cmd="emcon", on="Y"), CUT_LIMIT_S)
        done = self.ale_frames_done()[before:]
        self.assertEqual([(x.get("ok"), x.get("state")) for x in done], [(False, "calling")], done)
        self.cause(done[0]["why"], F11_CAUSES)
        self.assertIs(self.ok(cmd="status")["emcon"], True)
        self.release()
        got = []
        self.whole("ALE call: emcon", lambda: got.append(self.call()), was_on)
        self.b.api(cmd="ale_call_release", claim=got[0].get("claim"))  # refused when the call has ended by itself
        self.at_rest()

    def test_d_the_core_dies_in_the_middle_of_a_message(self):
        on = self.on_air(self.message, 2)
        was_on = self.cut("message: core killed", on, lambda: self.signal("SIGKILL"), CUT_LIMIT_S)
        self.last_why(AWAY_CAUSES)
        name = self.b.units.name(self.b.kind("core"))
        self.b.wait(lambda: name not in self.b.units.active(), "the end of the core")
        subprocess.run(["systemctl", "--user", "reset-failed", name], capture_output=True, timeout=60)
        t0 = time.time()
        self.b.start("core")
        self.b.ready("core")
        self.nothing_keys(t0, "the core's new start", 6)
        self.stand.release_station(self.b)  # it proves EMCON, cause restart, and then releases it
        self.b.wait(lambda: self.rt.SERVICE in ((self.b.ctl({"cmd": "status"}).get("sis") or {}).get("sockets") or []),
                    "the service's socket")
        self.nothing_keys(t0, "the release alone", 6)
        # This core never got the result: it must not show the message as sent.
        state = self.state(self.msg)
        print(f"the message that was cut: {self.msg} {state}", flush=True)
        self.assertNotIn(state, ("sent", "acked", "delivered"))
        if state in ("queued", "written"):
            self.ok(cmd="cancel", id=self.msg)
        self.whole("message: core killed", self.message, was_on)


if __name__ == "__main__":
    unittest.main()
