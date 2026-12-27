"""tools/station_char.py: the templated step 0 characterization of a tester station.

  python3 -I tests/test_station_char.py

No station and no real private dir: every instance is made under a temporary directory inside this checkout's .t/.
The station here is the anonymous label alpha-test, and its call the placeholder NOCALL.
"""
import argparse
import contextlib
import datetime
import hashlib
import io
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import unittest
import unittest.mock

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(REPO, "tools"))

import station_char as sc  # noqa: E402
import tester_scan as ts  # noqa: E402

sys.path.insert(0, HERE)
import test_wwv_timecode as twt  # noqa: E402  (its synthetic WWV audio; its tests run on their own)

SCRATCH = os.path.join(REPO, ".t")
# No test reads this host's testers checkout: the testers root is a scratch path that is never made, unless a test
# sets its own.
os.environ[sc.TESTERS_ENV] = os.path.join(SCRATCH, "no-testers-root", "stations")
LABEL = "alpha-test"
NOW = datetime.datetime(2026, 12, 4, 20, 36, 12, tzinfo=datetime.timezone.utc)


def full_profile():
    """A station every script can work: as the checklist's conditions describe Gangleri's kind of station."""
    p = sc.blank_profile(sc.template("profile.schema.json"), LABEL)
    p.update(call="NOCALL")
    p["approval"]["state"] = "approved"
    p["grant"].update(status="accepted", wording_version="2026-12-04")
    p["pc"].update(kind="x86-pc", arch="x86_64", data_store="yes")
    p["time"].update(sync="ntp", gps_pps="uno-r4-board")
    p["sound_card"].update(kind="scu-17", receive_stream="rtp-send")
    p["cat"]["interface"] = "scu-17"
    p["ptt"]["method"] = "rts"
    p["radio"].update(family="yaesu-5byte", data_file="ft897d.json")
    p["receiver"]["kind"] = "rsp2"
    p["tuner"]["kind"] = "ldg-at-200pc"
    p["power"]["ups"] = "none"
    p["dummy_load"]["present"] = "yes"
    return p


def statuses(profile):
    return {it["id"]: (st, [s for _, s, _ in parts]) for it, st, parts in sc.plan(profile)}


class Run:
    """main() with its output captured."""

    def __init__(self, root):
        self.root = root

    def __call__(self, *argv):
        lines = []
        rc = sc.main(["--private-root", self.root, *argv], out=lines.append)
        return rc, "\n".join(lines)


class Base(unittest.TestCase):
    def setUp(self):
        os.makedirs(SCRATCH, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=SCRATCH, prefix="station-char-")
        self.root = os.path.join(self.tmp.name, "stations")
        self.run = Run(self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def write_profile(self, profile):
        sc.write_private(os.path.join(self.root, LABEL, "profile.json"), profile)


class TestValidator(unittest.TestCase):
    def test_subset(self):
        s = {"type": "object", "additionalProperties": False, "required": ["a"],
             "properties": {"a": {"enum": ["x", "y"]}, "b": {"type": ["string", "null"], "pattern": "^\\d+$"},
                            "c": {"type": "array", "minItems": 1, "items": {"$ref": "#/$defs/s"}}},
             "$defs": {"s": {"type": "string"}}}
        self.assertEqual(sc.validate({"a": "x", "b": None, "c": ["q"]}, s), [])
        self.assertTrue(sc.validate({}, s))
        self.assertTrue(sc.validate({"a": "z"}, s))
        self.assertTrue(sc.validate({"a": "x", "d": 1}, s))
        self.assertTrue(sc.validate({"a": "x", "b": "1a"}, s))
        self.assertTrue(sc.validate({"a": "x", "c": []}, s))
        self.assertTrue(sc.validate({"a": "x", "c": [1]}, s))


class TestTemplate(unittest.TestCase):
    def setUp(self):
        self.schema = sc.template("profile.schema.json")
        self.checklist = sc.template("checklist.json")
        self.fields = sc.field_schemas(self.schema)

    def test_blank_profile_is_all_unknown(self):
        p = sc.blank_profile(self.schema, LABEL)
        self.assertEqual(sc.check_profile(p, self.schema), [])
        for f in self.fields:
            if f not in ("schema_version", "label"):
                self.assertEqual(sc.get(p, f), "unknown", f)

    def test_radio_files_match_plans_radios(self):
        files = sorted(f for f in os.listdir(sc.RADIOS_DIR) if f.endswith(".json"))
        self.assertEqual(sorted(self.fields["radio.data_file"]["enum"][2:]), files)
        self.assertEqual(sorted(self.checklist["conditions"]["radio_cat"][0]["in"]), files)
        families = {sc.load_json(os.path.join(sc.RADIOS_DIR, f))["family"] for f in files}
        self.assertLessEqual(families, set(self.fields["radio.family"]["enum"]))

    def test_conditions_name_real_fields_and_values(self):
        conds = [c for cs in self.checklist["conditions"].values() for c in cs]
        for it in self.checklist["items"]:
            for p in it["parts"]:
                conds += p.get("requires", [])
                for u in p.get("use", []):
                    self.assertIn(u, self.checklist["conditions"])
        for c in conds:
            if c["field"] == "pc.cpu_family":
                enum = ["x86", "arm", "other"]
            else:
                self.assertIn(c["field"], self.fields)
                enum = self.fields[c["field"]].get("enum")
            if enum:
                for v in c.get("in", []) + c.get("na", []):
                    self.assertIn(v, enum, c["field"])
            self.assertIn(c.get("else", "no-script"), ("no-script", "waits"))

    def test_items_and_choices(self):
        ids = [it["id"] for it in self.checklist["items"]]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(len(ids), 15)  # the roadmap's five PC, four read-only and five keyed items, and the ALE scan
        choices = sc.menu_choices()
        self.assertEqual(sorted(choices, key=lambda c: int(c[1:])), [f"e{n}" for n in range(1, 15)] + ["e18"])
        used = set()
        for it in self.checklist["items"]:
            self.assertIn(it["group"], self.checklist["groups"])
            for p in it["parts"]:
                if p.get("choice"):
                    self.assertIn(p["choice"], choices)
                    used.add(p["choice"])
                else:
                    self.assertTrue(p.get("script") or p.get("no_script"), p["name"])
        # every engineering kiosk choice measures a roadmap item, but e14 (the sweep leak check, issue #132) and e18
        # (the RSP's leakage into the radio, Alex 2026-12-26): neither is a roadmap item
        self.assertEqual(set(choices) - used, {"e14", "e18"})

    def test_every_path_named_exists(self):
        """Every repo path the checklist names, anywhere in its text, is in this checkout; the roadmap it cites lives
        in greybeard-marscomap and is the only path outside it."""
        text = read_text(os.path.join(sc.TEMPLATE, "checklist.json"))
        text = text.replace("greybeard-marscomap docs/alpha-onboarding-roadmap.md", "")
        paths = set(re.findall(r"\b((?:tools|scripts|docs|plans|templates|src|deploy)/[A-Za-z0-9_./-]*[A-Za-z0-9_])", text))
        self.assertIn("tools/eng_gates.py", paths)  # the pattern finds them
        missing = sorted(p for p in paths if not os.path.exists(os.path.join(REPO, p)))
        self.assertEqual(missing, [])
        for gone in ("tools/tx_chain.py", "tx_passband.py run", "ale-scan drives", "through gale-rx's"):
            self.assertNotIn(gone, text)

    def test_menu_reads(self):
        self.assertEqual(sc.menu_stations(), ["gangleri", "har"])
        choices = sc.menu_choices()
        self.assertEqual(choices["e1"], "python3 -I tools/eng_direct.py e1")  # m4_measure --pc in the take-over
        self.assertEqual(choices["e4"], "python3 -I tools/rx_passband.py")  # its --since is conditional
        self.assertEqual(choices["e5"], "python3 -I tools/radio_frontend.py --cat --raw")
        self.assertEqual(choices["e11"], "python3 -I tools/eng_direct.py e11")  # measured by eng_direct itself
        self.assertEqual(choices["e12"], "python3 -I tools/bench_steps.py both")

    def test_every_checklist_choice_resolves_in_the_real_menu(self):
        """This checkout's scripts/test-menu.sh and tools/eng_direct.py, as they are."""
        choices = sc.menu_choices()
        for it in self.checklist["items"]:
            for p in it["parts"]:
                if p.get("choice"):
                    self.assertIn(p["choice"], choices, p["name"])
                    self.assertNotIn("NOT IN THE MENU", sc.route(p, choices))
                    cmd = choices[p["choice"]].split()
                    path = cmd[2] if cmd[0] == "python3" else cmd[0]
                    self.assertTrue(os.path.isfile(os.path.join(REPO, path)), (p["choice"], path))
        self.assertNotIn("NOT IN THE MENU", "\n".join(sc.plan_lines(full_profile())))

    def test_eng_direct_table_is_read_not_copied(self):
        """The reader follows eng_direct's CHOICES, resolving single-tool choices to their captured argv and
        using the dispatcher for choices that run multiple tools or perform their own measurements."""
        import types
        import eng_direct
        direct = sc.eng_direct_choices()
        self.assertEqual(set(direct), set(eng_direct.CHOICES))
        a = types.SimpleNamespace(since=None)
        for choice in eng_direct.TOOL_CHOICES:
            seen = []
            orig = eng_direct.run_tool
            eng_direct.run_tool = lambda s, argv: seen.append(argv) or 0
            try:
                eng_direct.CHOICES[choice](types.SimpleNamespace(station=None), a)  # no station: no conditional
            finally:
                eng_direct.run_tool = orig
            if len(seen) > 1:
                self.assertEqual(direct[choice], f"python3 -I tools/eng_direct.py {choice}")
                continue
            argv = [os.path.relpath(x, REPO) if os.path.isabs(x) and x.startswith(REPO) else x for x in seen[0]]
            if argv[0] == sys.executable:
                argv[0] = "python3"
            self.assertEqual(direct[choice], " ".join(argv), choice)
        for choice in set(eng_direct.CHOICES) - set(eng_direct.TOOL_CHOICES):
            self.assertEqual(direct[choice], f"python3 -I tools/eng_direct.py {choice}")

    def test_eng_direct_reader(self):
        src = (
            'CHOICES = {"e1": c_e1, "e2": c_e2, "e3": c_e3}\n'
            'def c_e1(s, a):\n    return run_tool(s, [os.path.join(REPO, "scripts", "x.sh"), "--pc"])\n'
            'def c_e2(s, a):\n    """doc"""\n    return run_tool(s, py("y.py", "--cat", *([a.z] if a.z else [])))\n'
            'def c_e3(s, a):\n    x = 1\n    return run_tool(s, py("z.py"))\n')
        self.assertEqual(sc.eng_direct_choices(src), {"e1": "scripts/x.sh --pc", "e2": "python3 -I tools/y.py --cat",
                                                     "e3": "python3 -I tools/eng_direct.py e3"})
        menu = ('    e1) eng_direct "$st" "PC checks" e1 ;;\n    e2) eng_direct_keyed "$st" "Y" "e2$since" ;;\n'
                '    e4) eng_direct "$st" "Gone" e4 ;;\n')
        self.assertEqual(sc.menu_choices(menu, direct=sc.eng_direct_choices(src)),
                         {"e1": "scripts/x.sh --pc", "e2": "python3 -I tools/y.py --cat"})


class TestPlan(unittest.TestCase):
    def test_full_station(self):
        st = statuses(full_profile())
        self.assertEqual(st["power"], ("n/a", ["n/a"]))
        self.assertEqual(st["headroom"][1], ["applies", "applies", "applies", "applies"])
        self.assertEqual(st["whole_chain"][1], ["applies", "no-script", "no-script"])  # 2400V and 3G ALE
        for k in ("time", "sound_card_clock", "devices", "radio_identify", "front_end", "rx_passband",
                  "sdr_overload", "tx_bandpass", "ptt", "drive_level", "tuner"):
            self.assertEqual(st[k][0], "applies", k)

    def test_blank_station_blocks_everything_on_unknowns(self):
        p = sc.blank_profile(sc.template("profile.schema.json"), LABEL)
        for k, (s, parts) in statuses(p).items():
            self.assertNotIn("applies", parts, k)

    def test_rtl_sdr_on_a_pi(self):
        p = sc.blank_profile(sc.template("profile.schema.json"), LABEL)
        p["receiver"]["kind"] = "rtl-sdr"
        p["pc"]["kind"] = "raspberry-pi"
        st = statuses(p)
        self.assertEqual(sc.cpu_family(p), "arm")
        # the CPU, temperature and throttling read on a Pi; free space waits on pc.data_store; no decode run on ARM
        self.assertEqual(st["headroom"][1], ["applies", "applies", "blocked", "no-script"])
        self.assertEqual(st["sdr_overload"], ("blocked", ["blocked"]))  # record rx, once the ssh alias is known
        for k in ("tx_bandpass", "drive_level", "whole_chain"):
            self.assertEqual(st[k][0], "no-script", k)
        self.assertEqual(st["ptt"][1], ["blocked", "no-script"])  # the PTT LINE step needs no SDR
        self.assertEqual(st["front_end"][0], "blocked")

    def test_grant_and_dummy_load_wait(self):
        p = full_profile()
        p["grant"]["status"] = "declined"
        st = statuses(p)
        self.assertEqual(st["tx_bandpass"], ("waits", ["waits", "waits"]))
        self.assertEqual(st["tuner"][1], ["applies", "waits", "waits"])  # the read-only walk keys nothing
        self.assertEqual(st["radio_identify"][0], "applies")

    def test_other_radio(self):
        p = full_profile()
        p["radio"].update(family="icom-civ", data_file="ic7300.json")
        st = statuses(p)
        self.assertEqual(st["front_end"][0], "no-script")
        self.assertEqual(st["drive_level"][1], ["applies", "no-script"])
        self.assertEqual(st["tuner"][1], ["applies", "no-script", "applies"])

    def test_arch_wins_over_kind(self):
        p = full_profile()
        p["pc"].update(kind="other", arch="aarch64")
        self.assertEqual(sc.cpu_family(p), "arm")
        p["pc"]["arch"] = "unknown"
        self.assertEqual(sc.cpu_family(p), "unknown")

    def test_plan_lines_print_labels_only(self):
        p = full_profile()
        p["call"] = "NOCALL"
        p["cat"]["port"] = "/dev/secret-port"
        p["radio"]["model"] = "SECRETMODEL"
        text = "\n".join(sc.plan_lines(p))
        for v in ("NOCALL", "secret-port", "SECRETMODEL"):
            self.assertNotIn(v, text)
        self.assertIn("alpha-test is not one of them", text)
        self.assertIn("e7 (python3 -I tools/eng_direct.py e7)", text)


RX_ONLY = "receive-only station (ptt.method none)"
KEYED_ITEMS = ("tx_bandpass", "ptt", "drive_level", "whole_chain")


def receive_only_profile():
    """Gangleri's kind of station that never transmits: no PTT, and nothing else of keying known."""
    p = full_profile()
    p["ptt"]["method"] = "none"
    p["grant"].update(status="unknown", wording_version="unknown")
    p["dummy_load"]["present"] = "unknown"
    return p


class TestReceiveOnly(Base):
    def by_item(self, profile):
        return {it["id"]: (st, parts) for it, st, parts in sc.plan(profile)}

    def test_keyed_items_not_applicable(self):
        got = self.by_item(receive_only_profile())
        for item in KEYED_ITEMS:
            st, parts = got[item]
            self.assertEqual(st, "n/a", item)
            for p, s, reasons in parts:
                self.assertEqual((s, reasons[0]), ("n/a", RX_ONLY), (item, p["name"]))

    def test_tuner_keeps_its_read_only_walk(self):
        st, parts = self.by_item(receive_only_profile())["tuner"]
        self.assertEqual(st, "applies")  # its n/a parts do not count against it
        self.assertEqual([(p["choice"], s) for p, s, _ in parts], [("e6", "applies"), (None, "n/a"), ("e13", "n/a")])
        for p, s, reasons in parts[1:]:
            self.assertEqual(reasons, [RX_ONLY])

    def test_receive_items_keep_their_rules(self):
        rx, full = self.by_item(receive_only_profile()), self.by_item(full_profile())
        groups = {it["id"]: it["group"] for it in sc.template("checklist.json")["items"]}
        for item, group in groups.items():
            if group != "radio_keyed":
                self.assertEqual([(s, r) for _, s, r in rx[item][1]], [(s, r) for _, s, r in full[item][1]], item)
        rtl = receive_only_profile()
        rtl["receiver"]["kind"] = "rtl-sdr"
        st, parts = self.by_item(rtl)["sdr_overload"]  # the RTL-SDR's own command stands in for e3
        self.assertEqual((st, parts[0][0]["script"], parts[0][2]),
                         ("blocked", sc.RX_SCRIPT, ["access.ssh_host unknown"]))

    def test_wins_over_unknowns_and_other_ptt_methods_do_not(self):
        p = sc.blank_profile(sc.template("profile.schema.json"), LABEL)
        p.update(call="NOCALL")
        p["ptt"]["method"] = "none"
        got = self.by_item(p)
        for item in KEYED_ITEMS:
            self.assertEqual(got[item][0], "n/a", item)
        self.assertEqual(got["tuner"][0], "blocked")  # e6 still waits on tuner.kind
        self.assertEqual(got["radio_identify"][0], "blocked")
        for method, status in (("vox", "no-script"), ("unknown", "blocked"), ("rts", "applies")):
            q = full_profile()
            q["ptt"]["method"] = method
            self.assertEqual(self.by_item(q)["tx_bandpass"][0], status, method)

    def test_export_and_plan(self):
        self.run("new", LABEL)
        self.write_profile(receive_only_profile())
        rc, text = self.run("plan", LABEL)
        self.assertEqual(rc, 0, text)
        self.assertIn("tx_bandpass: n/a - Transmit bandpass", text)
        self.assertIn("      " + RX_ONLY, text)
        path = sc.cmd_export(self.root, LABEL, out=lambda _: None, now=NOW, commit="0123456789ab")
        by = {r["id"]: r for r in json.loads(read_text(path))["rows"]}
        for item in KEYED_ITEMS:
            self.assertEqual(by[item]["status"], "not applicable", item)
            self.assertIn(RX_ONLY, by[item]["reason"])
        self.assertEqual(by["tuner"]["status"], "not run")
        self.assertEqual(by["radio_identify"]["status"], "not run")


class TestInstance(Base):
    def test_default_private_parent_permissions(self):
        for existing_mode in (None, 0o750):
            with self.subTest(existing_mode=existing_mode), tempfile.TemporaryDirectory() as home:
                parent = os.path.join(home, "private")
                if existing_mode is not None:
                    os.mkdir(parent, existing_mode)
                with unittest.mock.patch.object(sc, "PRIVATE_ROOT", os.path.join(parent, "stations")):
                    self.assertEqual(sc.main(["new", LABEL], out=lambda _: None), 0)
                self.assertEqual(stat.S_IMODE(os.stat(parent).st_mode), existing_mode or 0o700)

    def test_new_makes_private_files_and_refuses_overwrite(self):
        rc, out = self.run("new", LABEL)
        self.assertEqual(rc, 0, out)
        d = os.path.join(self.root, LABEL)
        self.assertEqual(stat.S_IMODE(os.stat(d).st_mode), 0o700)
        for f in ("profile.json", "results.json"):
            self.assertEqual(stat.S_IMODE(os.stat(os.path.join(d, f)).st_mode), 0o600)
        res = json.load(open(os.path.join(d, "results.json")))
        self.assertEqual({r["status"] for r in res["rows"].values()}, {"not run"})
        self.assertEqual(len(res["rows"]), 15)
        before = open(os.path.join(d, "profile.json")).read()
        rc, out = self.run("new", LABEL)
        self.assertEqual(rc, 2)
        self.assertIn("nothing was overwritten", out)
        self.assertEqual(open(os.path.join(d, "profile.json")).read(), before)

    def test_label_must_be_a_label(self):
        for bad in ("../x", "A1", "x", "alpha 01", ""):
            rc, out = self.run("new", bad)
            self.assertEqual(rc, 2, bad)
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, "x")))

    def test_set(self):
        self.run("new", LABEL)
        self.assertEqual(self.run("set", LABEL, "receiver.kind", "rtl-sdr"), (0, "alpha-test: receiver.kind rtl-sdr"))
        rc, out = self.run("set", LABEL, "call", "NOCALL")
        self.assertEqual((rc, out), (0, "alpha-test: call recorded"))
        rc, out = self.run("set", LABEL, "call", "no call!")
        self.assertEqual(rc, 2)
        self.assertNotIn("no call!", out)
        rc, out = self.run("set", LABEL, "receiver.kind", "banana")
        self.assertEqual(rc, 2)
        self.assertEqual(self.run("set", LABEL, "receiver.colour", "red")[0], 2)
        self.assertEqual(self.run("set", LABEL, "label", "other")[0], 2)
        self.assertEqual(self.run("set", LABEL, "radio.data_file", "ft897d.json")[0], 0)
        rc, out = self.run("set", LABEL, "radio.family", "icom-civ")
        self.assertEqual(rc, 2)
        self.assertIn("ft897d.json is family yaesu-5byte", out)
        p = json.load(open(os.path.join(self.root, LABEL, "profile.json")))
        self.assertEqual((p["receiver"]["kind"], p["call"], p["radio"]["family"]), ("rtl-sdr", "NOCALL", "unknown"))
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.root, LABEL, "profile.json")).st_mode), 0o600)

    def test_show_hides_free_text(self):
        self.run("new", LABEL)
        self.run("set", LABEL, "call", "NOCALL")
        self.run("set", LABEL, "pc.cpu", "SECRETCPU")
        rc, out = self.run("show", LABEL)
        self.assertEqual(rc, 0)
        self.assertNotIn("NOCALL", out)
        self.assertNotIn("SECRETCPU", out)
        self.assertIn("call: recorded", out)
        self.assertIn("results: 15 not run", out)

    def test_no_instance(self):
        self.assertEqual(self.run("plan", LABEL)[0], 2)


class TestStationRoot(unittest.TestCase):
    """station_root: --private-root wins; else the testers root when it holds the label; else the private root. new
    --tester makes a station under the testers root, plain new under the private root."""

    def setUp(self):
        os.makedirs(SCRATCH, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=SCRATCH, prefix="station-root-")
        self.private = os.path.join(self.tmp.name, "private", "stations")
        self.checkout = os.path.join(self.tmp.name, "greybeard-testers")
        os.mkdir(self.checkout)
        self.testers = os.path.join(self.checkout, "stations")
        self.patches = [unittest.mock.patch.object(sc, "PRIVATE_ROOT", self.private),
                        unittest.mock.patch.object(sc, "TESTERS_ROOT", os.path.join(self.tmp.name, "default-unused")),
                        unittest.mock.patch.dict(os.environ, {sc.TESTERS_ENV: self.testers})]
        for p in self.patches:
            p.start()
        quiet = lambda _: None  # noqa: E731
        for ref in ("gangleri", "har"):
            self.assertEqual(sc.main(["new", ref], out=quiet), 0)

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def run_main(self, *argv):
        lines = []
        rc = sc.main(list(argv), out=lines.append)
        return rc, "\n".join(lines)

    def test_reference_stations_resolve_to_the_private_root(self):
        os.makedirs(os.path.join(self.testers, "tester-one"), mode=0o700)
        for ref in ("gangleri", "har"):
            self.assertEqual(sc.station_root(ref), self.private)
            self.assertTrue(os.path.isfile(os.path.join(self.private, ref, "profile.json")))
            self.assertFalse(os.path.exists(os.path.join(self.testers, ref)))
            self.assertEqual(self.run_main("show", ref)[0], 0)

    def test_new_tester_makes_it_under_the_testers_root_with_private_modes(self):
        rc, out = self.run_main("new", "tester-one", "--tester")
        self.assertEqual(rc, 0, out)
        d = os.path.join(self.testers, "tester-one")
        self.assertEqual(stat.S_IMODE(os.stat(self.testers).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(d).st_mode), 0o700)
        for f in ("profile.json", "results.json"):
            self.assertEqual(stat.S_IMODE(os.stat(os.path.join(d, f)).st_mode), 0o600)
        self.assertFalse(os.path.exists(os.path.join(self.private, "tester-one")))
        self.assertEqual(sc.station_root("tester-one"), self.testers)
        # every later command finds it there with no option
        self.assertEqual(self.run_main("set", "tester-one", "call", "NOCALL"), (0, "tester-one: call recorded"))
        self.assertEqual(json.load(open(os.path.join(d, "profile.json")))["call"], "NOCALL")
        rc, out = self.run_main("export", "tester-one")
        self.assertEqual(rc, 0, out)
        path = out.splitlines()[0]
        self.assertEqual(os.path.dirname(path), d)
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        self.assertEqual([n for n in os.listdir(d) if n.endswith(".new")], [])

    def test_plain_new_stays_in_the_private_root(self):
        self.assertEqual(self.run_main("new", "tester-two")[0], 0)
        self.assertTrue(os.path.isdir(os.path.join(self.private, "tester-two")))
        self.assertFalse(os.path.exists(self.testers))

    def test_testers_root_wins_when_it_holds_the_label(self):
        self.assertEqual(self.run_main("new", "tester-one", "--tester")[0], 0)
        os.makedirs(os.path.join(self.private, "tester-one"), mode=0o700)  # a stray copy the resolver must not pick
        self.assertEqual(sc.station_root("tester-one"), self.testers)
        self.assertEqual(sc.station_root("no-such"), self.private)

    def test_explicit_private_root_wins(self):
        self.assertEqual(self.run_main("new", "tester-one", "--tester")[0], 0)
        other = os.path.join(self.tmp.name, "explicit")
        self.assertEqual(sc.station_root("tester-one", private_root=other), other)
        self.assertEqual(self.run_main("--private-root", other, "show", "tester-one")[0], 2)  # not there
        self.assertEqual(self.run_main("--private-root", other, "new", "tester-one")[0], 0)
        self.assertTrue(os.path.isdir(os.path.join(other, "tester-one")))
        rc, out = self.run_main("--private-root", other, "new", "tester-x", "--tester")
        self.assertEqual(rc, 2)
        self.assertIn("give one", out)

    def test_option_beats_env_beats_default(self):
        self.assertEqual(sc.testers_root(), self.testers)
        self.assertEqual(sc.testers_root("/elsewhere/stations"), "/elsewhere/stations")
        with unittest.mock.patch.dict(os.environ, {sc.TESTERS_ENV: ""}):
            self.assertEqual(sc.testers_root(), sc.TESTERS_ROOT)
        os.environ.pop(sc.TESTERS_ENV)
        self.assertEqual(sc.testers_root(), sc.TESTERS_ROOT)
        self.assertEqual(sc.TESTERS_ROOT, os.path.join(self.tmp.name, "default-unused"))

    def test_testers_root_option(self):
        other_checkout = os.path.join(self.tmp.name, "other-checkout")
        os.mkdir(other_checkout)
        troot = os.path.join(other_checkout, "stations")
        self.assertEqual(self.run_main("--testers-root", troot, "new", "tester-one", "--tester")[0], 0)
        self.assertTrue(os.path.isdir(os.path.join(troot, "tester-one")))
        self.assertFalse(os.path.exists(self.testers))
        self.assertEqual(self.run_main("show", "tester-one")[0], 2)  # the env's root does not hold it
        self.assertEqual(self.run_main("--testers-root", troot, "show", "tester-one")[0], 0)

    def test_neither_root_hides_the_other(self):
        rc, out = self.run_main("new", "gangleri", "--tester")
        self.assertEqual(rc, 2)
        self.assertIn("would hide it", out)
        self.assertFalse(os.path.exists(os.path.join(self.testers, "gangleri")))
        self.assertEqual(self.run_main("new", "tester-one", "--tester")[0], 0)
        rc, out = self.run_main("new", "tester-one")
        self.assertEqual(rc, 2)
        self.assertIn("would be hidden", out)
        self.assertFalse(os.path.exists(os.path.join(self.private, "tester-one")))

    def test_new_tester_needs_the_checkout(self):
        missing = os.path.join(self.tmp.name, "not-cloned", "stations")
        rc, out = self.run_main("--testers-root", missing, "new", "tester-one", "--tester")
        self.assertEqual(rc, 2)
        self.assertIn("no testers checkout", out)
        self.assertFalse(os.path.exists(os.path.dirname(missing)))

    def test_a_bad_label_is_refused_before_any_path(self):
        for bad in ("../gangleri", "A1", ""):
            self.assertEqual(self.run_main("show", bad)[0], 2, bad)
            with self.assertRaises(sc.Refused):
                sc.station_root(bad)


class TestExport(Base):
    def export(self, out_dir=None, now=NOW):
        lines = []
        try:
            path = sc.cmd_export(self.root, LABEL, out_dir, out=lines.append, now=now, commit="0123456789ab")
        except sc.Refused as e:
            return None, str(e)
        return path, lines

    def test_name_schema_mode_and_hash(self):
        self.run("new", LABEL)
        self.write_profile(full_profile())
        path, lines = self.export()
        self.assertEqual(os.path.basename(path), "NOCALL-20261204T2036Z.json")
        self.assertRegex(os.path.basename(path), r"^[A-Z0-9]{3,10}-\d{8}T\d{4}Z\.json$")
        self.assertEqual(os.path.dirname(path), os.path.join(self.root, LABEL))
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        data = open(path, "rb").read()
        self.assertEqual(lines, [path, "sha256 " + hashlib.sha256(data).hexdigest()])
        doc = json.loads(data)
        self.assertEqual(sc.validate(doc, sc.template("export.schema.json")), [])
        self.assertEqual(doc["generated_utc"], "2026-12-04T20:36:12Z")
        self.assertEqual(doc["template_version"], "0123456789ab")
        self.assertEqual((doc["label"], doc["call"]), (LABEL, "NOCALL"))
        self.assertEqual([r["id"] for r in doc["rows"]], [it["id"] for it in sc.template("checklist.json")["items"]])
        by = {r["id"]: r for r in doc["rows"]}
        self.assertEqual((by["power"]["status"], by["power"]["reason"]), ("not applicable", "UPS present and on-battery detection: no UPS"))
        self.assertEqual(by["tx_bandpass"]["status"], "not run")
        self.assertEqual(by["tx_bandpass"]["script"],
                         "e7 (python3 -I tools/eng_direct.py e7); e8 (python3 -I tools/eng_direct.py e8)")
        self.assertEqual(by["tx_bandpass"]["group"], "radio keyed")
        self.assertIsNone(by["tx_bandpass"]["reason"])

    def test_refuses_overwrite_and_a_new_minute_is_a_new_file(self):
        self.run("new", LABEL)
        self.write_profile(full_profile())
        first, _ = self.export()
        before = open(first, "rb").read()
        path, why = self.export(now=NOW + datetime.timedelta(seconds=30))
        self.assertIsNone(path)
        self.assertIn("a new run is a new file", why)
        self.assertEqual(open(first, "rb").read(), before)
        second, _ = self.export(now=NOW + datetime.timedelta(minutes=1))
        self.assertEqual(os.path.basename(second), "NOCALL-20261204T2037Z.json")

    def test_out_dir(self):
        self.run("new", LABEL)
        self.write_profile(full_profile())
        out = os.path.join(self.tmp.name, "out")
        os.mkdir(out)
        path, _ = self.export(out_dir=out)
        self.assertEqual(os.path.dirname(path), out)
        self.assertIsNone(self.export(out_dir=os.path.join(out, "missing"))[0])
        rc, text = self.run("export", LABEL, "--out", out)  # main(): this minute's file is a different name
        self.assertEqual(rc, 0, text)
        self.assertRegex(text.splitlines()[0], r"/NOCALL-\d{8}T\d{4}Z\.json$")

    def test_call_unknown_refused(self):
        self.run("new", LABEL)
        path, why = self.export()
        self.assertIsNone(path)
        self.assertIn("call is unknown", why)

    def test_blocked_rows_and_recorded_results(self):
        self.run("new", LABEL)
        for f, v in (("call", "NOCALL"), ("receiver.kind", "rtl-sdr"), ("pc.kind", "raspberry-pi")):
            self.run("set", LABEL, f, v)
        rpath = os.path.join(self.root, LABEL, "results.json")
        res = json.load(open(rpath))
        res["rows"]["headroom"] = {"status": "pass", "results": [{"label": "CPU busy, peak", "value": "0.4 of 4"}],
                                   "date": "2026-12-04", "script": "e1", "commit": "0123456789ab"}
        sc.write_private(rpath, res)
        path, _ = self.export()
        by = {r["id"]: r for r in json.load(open(path))["rows"]}
        self.assertEqual(by["headroom"]["status"], "pass")
        self.assertEqual(by["headroom"]["results"], [{"label": "CPU busy, peak", "value": "0.4 of 4"}])
        self.assertEqual(by["sdr_overload"]["status"], "blocked")
        self.assertIn("access.ssh_host unknown", by["sdr_overload"]["reason"])
        self.assertEqual(by["sdr_overload"]["waits_on"], "station")
        self.assertEqual(by["front_end"]["status"], "blocked")
        self.assertIn("radio.data_file unknown", by["front_end"]["reason"])

    def test_waits_on(self):
        """station for a row blocked on an unknown profile fact, us for no script (the power primitive among them),
        null for every other status; optional in the schema, so an older export still validates."""
        self.run("new", LABEL)
        self.run("set", LABEL, "call", "NOCALL")
        doc = json.load(open(self.export()[0]))
        by = {r["id"]: r for r in doc["rows"]}
        self.assertEqual((by["front_end"]["status"], by["front_end"]["waits_on"]), ("blocked", "station"))
        self.assertEqual((by["power"]["status"], by["power"]["waits_on"]), ("blocked", "us"))
        self.assertIn("the power-management primitive does not exist yet", by["power"]["reason"])
        p = full_profile()
        p["grant"]["status"] = "declined"
        p["power"]["ups"] = "present"
        p["radio"].update(family="icom-civ", data_file="ic7300.json")
        self.write_profile(p)
        rpath = os.path.join(self.root, LABEL, "results.json")
        res = json.load(open(rpath))
        res["rows"]["headroom"] = {"status": "pass", "results": [], "date": "2026-12-04", "script": "e1",
                                   "commit": "0123456789ab"}
        sc.write_private(rpath, res)
        doc = json.load(open(self.export(now=NOW + datetime.timedelta(minutes=1))[0]))
        by = {r["id"]: r for r in doc["rows"]}
        want = {"power": ("blocked", "us"),               # UPS present: the primitive is ours to build
                "front_end": ("blocked", "us"),           # no script reads the IC-7300's EEPROM
                "tx_bandpass": ("blocked", None),         # waits on the owner's grant: neither
                "headroom": ("pass", None), "time": ("not run", None)}
        for item, (status, waits) in want.items():
            self.assertEqual((by[item]["status"], by[item]["waits_on"]), (status, waits), item)
        for r in doc["rows"]:
            self.assertIn("waits_on", r)
            if r["status"] != "blocked":
                self.assertIsNone(r["waits_on"], r["id"])
        schema = sc.template("export.schema.json")
        self.assertEqual(sc.validate(doc, schema), [])
        old = json.loads(json.dumps(doc))
        for r in old["rows"]:
            del r["waits_on"]  # an export from before the field
        self.assertEqual(sc.validate(old, schema), [])
        bad = json.loads(json.dumps(doc))
        bad["rows"][0]["waits_on"] = "owner"
        self.assertTrue(sc.validate(bad, schema))

    def test_result_values_must_be_strings(self):
        self.run("new", LABEL)
        self.run("set", LABEL, "call", "NOCALL")
        rpath = os.path.join(self.root, LABEL, "results.json")
        res = json.load(open(rpath))
        res["rows"]["time"]["results"] = [{"label": "offset", "value": 1.5}]
        sc.write_private(rpath, res)
        path, why = self.export()
        self.assertIsNone(path)
        self.assertIn("does not validate", why)

    def test_export_schema_rejects_bad_rows(self):
        self.run("new", LABEL)
        self.write_profile(full_profile())
        doc = json.load(open(self.export()[0]))
        schema = sc.template("export.schema.json")
        for mutate in (lambda d: d["rows"][0].update(status="done"),
                       lambda d: d["rows"][0].update(group="pc"),
                       lambda d: d["rows"][0].pop("reason"),
                       lambda d: d.update(call="unknown"),
                       lambda d: d.update(generated_utc="2026-12-04 20:36")):
            bad = json.loads(json.dumps(doc))
            mutate(bad)
            self.assertTrue(sc.validate(bad, schema))


def pc_rows(**over):
    """Rows in the shape tools/m4_measure.py pc writes them (time and GPS from its own row functions)."""
    import m4_measure
    rows = {"headroom": {"status": "PASS", "samples": 60, "ncpu": 4, "cpu_mean": 0.31, "cpu_peak": 1.2,
                         "pkg_temp_max": 52.0, "mem": {"used_mib": 1800, "total_mib": 7800},
                         "why": "60 samples: mean 0.31 CPUs busy"},
            "time": m4_measure.time_row("NTP"),
            "gps_pps": {"status": "SKIP", "why": "no GPS board and no radio head with its own clock"},
            "sound_card": {"status": "PASS", "ppm": 1.23, "se_ppm": 0.08, "blocks": 58, "runs": 1, "seconds": 598.2,
                           "why": "+1.23 ppm +- 0.08 against the host clock"},
            "devices": {"status": "PASS", "devices": {"CAT port": True, "radio audio": True, "SDR 1": True},
                        "baseline": "written", "why": "3 devices present; baseline written"},
            "wwv": m4_measure.wwv_pc_hook()}
    rows.update(over)
    return rows


RUN_UTC = "2026-12-03T10:00:00Z"


def read_text(path, mode="r"):
    with open(path, mode) as f:
        return f.read()


class FakePc:
    """Stands in for the e1 command: writes step0-pc.json with m4_measure.pc itself, from given rows, and returns
    rc (by default the code m4_measure.pc returns). Records the argv it was given."""

    def __init__(self, rows, rc=None, write=True):
        self.rows, self.rc, self.write, self.argv = rows, rc, write, None

    def __call__(self, argv, cwd):
        import m4_measure
        self.argv, self.cwd = argv, cwd
        out = argv[argv.index("--out") + 1]
        self.scratch = out
        if not self.write:
            return 0 if self.rc is None else self.rc
        with contextlib.redirect_stdout(io.StringIO()):
            got = m4_measure.pc(argparse.Namespace(out=out), rows=self.rows)
        path = os.path.join(out, "step0-pc.json")
        with open(path) as f:
            rep = json.load(f)
        rep["when_utc"] = RUN_UTC  # the run's own time, which the row's date is taken from
        with open(path, "w") as f:
            json.dump(rep, f)
        self.report = rep
        return got if self.rc is None else self.rc


class RecordBase(Base):
    """The helpers of the record tests."""

    def setUp(self):
        super().setUp()
        self.run("new", LABEL)
        self.write_profile(full_profile())
        self.rpath = os.path.join(self.root, LABEL, "results.json")

    def record(self, fake):
        lines = []
        try:
            sc.cmd_record(self.root, LABEL, "pc", out=lines.append, runner=fake, now=NOW, commit="0123456789ab")
        except sc.Refused as e:
            return None, str(e)
        return json.loads(read_text(self.rpath))["rows"], lines

    def assert_nothing_recorded(self, fake, why):
        before = read_text(self.rpath, "rb")
        rows, text = self.record(fake) if not isinstance(fake, str) else self.record_from(fake)
        self.assertIsNone(rows)
        self.assertIn(why, text)
        self.assertIn("nothing was recorded", text)
        self.assertEqual(read_text(self.rpath, "rb"), before)
        self.assertEqual(sorted(os.listdir(os.path.join(self.root, LABEL))), ["profile.json", "results.json"])

    def record_from(self, path):
        lines = []
        try:
            sc.cmd_record(self.root, LABEL, "pc", out=lines.append, from_file=path, now=NOW)
        except sc.Refused as e:
            return None, str(e)
        return json.loads(read_text(self.rpath))["rows"], lines

    def report_file(self, measured, **over):
        fake = FakePc(measured)
        os.makedirs(os.path.join(self.tmp.name, "run"), exist_ok=True)
        fake(["e1", "--out", os.path.join(self.tmp.name, "run")], REPO)
        rep = dict(fake.report, **over)
        path = os.path.join(self.tmp.name, "run", "step0-pc.json")
        with open(path, "w") as f:
            json.dump(rep, f)
        return path


class TestRecord(RecordBase):
    def test_pass(self):
        fake = FakePc(pc_rows())
        rows, lines = self.record(fake)
        self.assertEqual(fake.argv, [os.path.join(REPO, "scripts", "m4_measure.sh"), "--pc", "--out", fake.scratch])
        self.assertEqual(os.path.dirname(fake.scratch), os.path.join(self.root, LABEL))
        self.assertFalse(os.path.exists(fake.scratch))
        self.assertEqual(lines, [f"{LABEL}: scripts/m4_measure.sh --pc exited 0; headroom pass, time pass, "
                                 "sound_card_clock pass, devices pass"])
        for item in ("headroom", "time", "sound_card_clock", "devices"):
            self.assertEqual((rows[item]["status"], rows[item]["date"], rows[item]["script"], rows[item]["commit"]),
                             ("pass", "2026-12-03", "e1 (scripts/m4_measure.sh --pc)", "0123456789ab"))
        val = {item: {r["label"]: r["value"] for r in rows[item]["results"]} for item in rows}
        self.assertEqual(val["headroom"], {"idle baseline": "PASS", "samples in the last hour": "60", "CPUs": "4",
                                           "CPUs busy, mean": "0.31", "CPUs busy, peak": "1.2",
                                           "package temperature max, C": "52", "memory used, MiB": "1800",
                                           "memory total, MiB": "7800"})
        self.assertEqual(val["time"], {"clock synchronized": "yes", "GPS time": "none fitted"})
        self.assertEqual(val["sound_card_clock"], {"rate error, ppm": "+1.23", "standard error, ppm": "0.08",
                                                   "clean blocks": "58", "runs": "1", "seconds heard": "598.2"})
        self.assertEqual(val["devices"], {"CAT port": "present", "radio audio": "present", "SDR 1": "present",
                                          "baseline": "written"})
        self.assertEqual(rows["power"]["status"], "not run")  # the other rows are untouched
        self.assertEqual(stat.S_IMODE(os.stat(self.rpath).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.dirname(self.rpath)).st_mode), 0o700)
        self.assertEqual(sc.validate(json.loads(read_text(self.rpath)), sc.template("results.schema.json")), [])
        path = sc.cmd_export(self.root, LABEL, out=lambda _: None, now=NOW, commit="0123456789ab")
        by = {r["id"]: r for r in json.loads(read_text(path))["rows"]}
        self.assertEqual((by["devices"]["status"], by["devices"]["script"]), ("pass", "e1 (scripts/m4_measure.sh --pc)"))

    def test_fail_and_not_measured(self):
        import m4_measure
        rows, _ = self.record(FakePc(pc_rows(
            time=m4_measure.time_row("none"),
            sound_card={"status": "FAIL", "why": "no measurement: 3 clean 10 s blocks of the stream, fewer than 12",
                        "blocks": 3, "runs": 1, "seconds": 31.0},
            headroom={"status": "NOT MEASURED", "why": "no health_sample samples in the last hour"},
            devices={"status": "FAIL", "devices": {"CAT port": False, "radio audio": True},
                     "why": "CAT port: not present under its stable name"})))
        st = {k: rows[k]["status"] for k in ("headroom", "time", "sound_card_clock", "devices")}
        self.assertEqual(st, {"headroom": "not run", "time": "fail", "sound_card_clock": "fail", "devices": "fail"})
        val = {k: {r["label"]: r["value"] for r in rows[k]["results"]} for k in st}
        self.assertEqual(val["headroom"], {"idle baseline": "NOT MEASURED",
                                           "why": "no health_sample samples in the last hour"})
        self.assertEqual(val["time"]["clock synchronized"], "no")
        self.assertEqual(val["sound_card_clock"]["clean blocks"], "3")
        self.assertEqual(val["devices"], {"CAT port": "missing", "radio audio": "present",
                                          "why": "CAT port: not present under its stable name"})

    def test_gps_board(self):
        import m4_measure
        gps = m4_measure.board_row({"source": "pps", "fix": True, "sats": 9, "host_minus_utc_ms": 0.02,
                                    "uncertainty_ms": 0.01}, 1.0)
        rows, _ = self.record(FakePc(pc_rows(gps_pps=gps)))
        self.assertEqual(rows["time"]["status"], "pass")
        val = {r["label"]: r["value"] for r in rows["time"]["results"]}
        self.assertEqual((val["GPS time"], val["GPS timing"], val["host minus UTC, ms"]), ("PASS", "GPS PPS", "0.02"))
        rows, _ = self.record(FakePc(pc_rows(gps_pps={"status": "NOT MEASURED", "why": "no RTCP NOTE heard"})))
        self.assertEqual(rows["time"]["status"], "not run")

    def test_the_exit_code_gates(self):
        self.assert_nothing_recorded(FakePc(pc_rows(), rc=2), "exited 2")
        self.assert_nothing_recorded(FakePc(pc_rows(), rc=1), "exited 1 and its report says INCOMPLETE")
        fail = pc_rows(devices={"status": "FAIL", "devices": {}, "why": "x"})
        self.assert_nothing_recorded(FakePc(fail, rc=0), "exited 0 and its report says FAIL")
        self.assert_nothing_recorded(FakePc(pc_rows(), write=False), "no readable step0-pc.json")
        rows = pc_rows()
        del rows["gps_pps"]
        self.assert_nothing_recorded(self.report_file(pc_rows(), rows=rows), "no readable time row")

    def test_drops_frequencies_serials_calls_and_private_values(self):
        p = full_profile()
        p["radio"]["model"] = "Testmodel"
        self.write_profile(p)
        rows, lines = self.record(FakePc(pc_rows(devices={
            "status": "FAIL", "devices": {"CAT port": True, "Q0QQ": True},
            "why": "SDR 1: tuned 7.0 MHz",
            "baseline": "ABCDEF0123456789"}), rc=1))
        val = {r["label"]: r["value"] for r in rows["devices"]["results"]}
        self.assertEqual(val, {"CAT port": "present"})
        self.assertEqual(lines[:3], ["devices: dropped a result: it carries a call",
                                     "devices: dropped 'baseline': it carries a serial",
                                     "devices: dropped 'why': it carries a frequency"])
        for text, why in (("NOCALL here", "a private profile value"), ("testmodel", "a private profile value"),
                          ("14070000", "a frequency"), ("3 kHz", "a frequency"), ("q0qq", "a call"),
                          ("a1b2c3d4e5", "a serial")):
            self.assertEqual(sc.unsafe(text, p), why, text)
        for text in ("+1.23", "0.08", "rate error, ppm", "held across a reboot", "GPS PPS", "SDR 1", "CAT port",
                     "package temperature max, C", "CAT port: not the SCU-17 with the serial number gale-rx.conf pins",
                     "2026-12-04", "PTT port: not the SCU-17's interface 01"):
            self.assertIsNone(sc.unsafe(text, p), text)
        self.assertNotIn("Q0QQ", read_text(self.rpath))

    def test_from_file(self):
        import m4_measure
        path = self.report_file(pc_rows(time=m4_measure.time_row("none")))
        rows, lines = self.record_from(path)
        self.assertEqual(lines, [f"{LABEL}: read step0-pc.json; headroom pass, time fail, sound_card_clock pass, "
                                 "devices pass"])
        self.assertEqual((rows["time"]["status"], rows["time"]["date"], rows["time"]["script"], rows["time"]["commit"]),
                         ("fail", "2026-12-03", "e1 (scripts/m4_measure.sh --pc)", "unknown"))
        self.assertTrue(os.path.exists(path))  # the file read is left where it is
        rc, text = self.run("record", LABEL, "pc", "--from", path)
        self.assertEqual(rc, 0, text)

    def test_from_file_must_follow_its_rows(self):
        self.assert_nothing_recorded(self.report_file(pc_rows(), overall="PASS"), "does not follow its rows")  # WWV SKIP
        self.assert_nothing_recorded(self.report_file(pc_rows(), overall="FAIL"), "does not follow its rows")
        self.assert_nothing_recorded(self.report_file(pc_rows(), rows=[]), "is not a step0-pc.json")
        missing = os.path.join(self.tmp.name, "nosuch.json")
        self.assert_nothing_recorded(missing, "cannot be read as JSON")

    def test_the_menu_does_not_name_the_command(self):
        """record pc runs PC_COMMAND whatever the menu's e1 says: the menu is never read for it."""
        fake = FakePc(pc_rows())
        with unittest.mock.patch.object(sc, "read_menu", side_effect=AssertionError("the menu was read")):
            sc.cmd_record(self.root, LABEL, "pc", out=lambda _: None, runner=fake, now=NOW, commit="0123456789ab")
        self.assertEqual(fake.argv[:2], [os.path.join(REPO, "scripts", "m4_measure.sh"), "--pc"])
        self.assertEqual(sc.pc_command()[0], "scripts/m4_measure.sh --pc")

    def test_cli_takes_no_status_or_value(self):
        for argv in (("record", LABEL), ("record", LABEL, "pc", "pass"), ("record", LABEL, "pc", "--status", "pass"),
                     ("record", LABEL, "headroom"), ("record", LABEL, "pc", "--value", "1")):
            rc, _ = self.run(*argv)
            self.assertEqual(rc, 2, argv)
        rc, text = self.run("record", "nosuch", "pc")
        self.assertEqual((rc, text), (2, "refused: no instance nosuch; make it with: new nosuch"))

    def test_numbers_keep_two_decimals(self):
        self.assertEqual([sc.num(v) for v in (52.0, 0.31, 2.345, 1.5678, 1834.56, 21000.5, 7, 598.2)],
                         ["52", "0.31", "2.35", "1.57", "1835", "21000", "7", "598.2"])

    def test_new_rows_fill_headroom(self):
        import m4_measure
        rows, _ = self.record(FakePc(pc_rows(
            platform={"status": "PASS", "cpu_model": "Cortex-A72", "board": "Raspberry Pi 4 Model B Rev 1.4",
                      "arch": "aarch64", "logical_cpus": 4, "max_ghz": 1.8, "why": "x"},
            temperature={"status": "PASS", "temp_c": 51.6, "why": "51.6 C now"},
            throttling=m4_measure.throttling_row(which=lambda _: "vcgencmd", run=lambda _: "throttled=0x20000"),
            storage={"status": "PASS", "root_free_gib": 21.4, "root_total_gib": 58.2, "store": "not mounted",
                     "why": "x"})))
        val = {r["label"]: r["value"] for r in rows["headroom"]["results"]}
        self.assertEqual(rows["headroom"]["status"], "pass")
        for k, v in (("CPU", "Cortex-A72"), ("CPU max clock, GHz", "1.8"), ("temperature now, C", "51.6"),
                     ("throttling flags", "0x20000"), ("root free, GiB", "21.4"), ("data store", "not mounted")):
            self.assertEqual(val[k], v, k)
        rows, _ = self.record(FakePc(pc_rows(storage={"status": "FAIL", "root_free_gib": 0.4, "root_total_gib": 58.2,
                                                      "store": "not mounted", "why": "under 1 GiB free"})))
        self.assertEqual(rows["headroom"]["status"], "fail")



ALIAS = "tester-example"

# Fake ssh and scp for record --ssh: they log their argv (one JSON list a line) and act on this host's own files
# under FAKE_HOME, which stands for the station's home. ssh runs the remote command with bash, HOME=FAKE_HOME, except
# e1's run: that checks e1's files are in the scratch, writes FAKE_REPORT as step0-pc.json in --out and exits
# FAKE_RC. scp strips the "ALIAS:" of a remote path. FAKE_FAIL names one step to fail: make, copy, run, fetch,
# remove; for record rx's time code also code-capture, decode (the decoder exits 127), junk (it writes a result that
# is not one) and fetch-code. FAKE_IMPORTS=1 has the run import every copied tools/ module from the scratch first.
FAKE_SSH = r"""
import json, os, re, subprocess, sys
argv = sys.argv[1:]
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(json.dumps(["ssh", *argv]) + "\n")
i = 0
while argv[i] == "-o":
    i += 2
cmd = argv[i + 1]
fail = os.environ.get("FAKE_FAIL", "")
if cmd == "uname -m" and fail != "unreachable":
    print(os.environ.get("FAKE_ARCH", "aarch64"))
    sys.exit(0)
m = re.match(r"^cd (\S+) && scripts/m4_measure\.sh --pc --out (\S+)$", cmd)
if m:
    tree, out = m.groups()
    if fail == "run":
        sys.exit(int(os.environ["FAKE_RUN_RC"]))
    if not (os.access(os.path.join(tree, "scripts", "m4_measure.sh"), os.X_OK)
            and os.path.isfile(os.path.join(tree, "tools", "m4_measure.py")) and os.path.isdir(out)):
        sys.exit(3)
    if os.environ.get("FAKE_IMPORTS"):
        mods = sorted(f[:-3] for f in os.listdir(os.path.join(tree, "tools")))
        code = "import sys; sys.path.insert(0, 'tools'); " + "; ".join(f"import {x}" for x in mods)
        r = subprocess.run([sys.executable, "-I", "-c", code], cwd=tree, capture_output=True, text=True)
        if r.returncode:
            sys.stderr.write(r.stderr)
            sys.exit(4)
    if os.environ.get("FAKE_REPORT"):
        with open(os.environ["FAKE_REPORT"]) as a, open(os.path.join(out, "step0-pc.json"), "w") as b:
            b.write(a.read())
    sys.exit(int(os.environ.get("FAKE_RC", "0")))
if fail == "unreachable" or (fail == "stop-unreachable" and "still running" in cmd):
    sys.exit(255)
if fail == "code-capture" and "rtl_fm" in cmd and " -M am " in cmd:
    sys.exit(255)
if fail in ("decode", "junk") and cmd.startswith("python3 -I "):
    if fail == "junk":
        out = cmd.split()[cmd.split().index("--out") + 1]
        with open(out, "w") as f:
            f.write('{"format": 1, "decoded": "yes"}')
        sys.exit(0)
    sys.exit(127)
if (fail == "make" and "mktemp" in cmd) or (fail == "remove" and cmd.startswith("rm ")):
    sys.exit(255 if fail == "make" else 1)
sys.exit(subprocess.run(["bash", "-c", cmd], env=dict(os.environ, HOME=os.environ["FAKE_HOME"])).returncode)
"""
FAKE_SCP = r"""
import json, os, shutil, sys
argv = sys.argv[1:]
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(json.dumps(["scp", *argv]) + "\n")
rest, i = [], 0
while i < len(argv):
    if argv[i] == "-o":
        i += 2
        continue
    if argv[i] not in ("-q", "-p"):
        rest.append(argv[i])
    i += 1
fail = os.environ.get("FAKE_FAIL", "")
alias = os.environ["FAKE_ALIAS"] + ":"
if (fail == "copy" and rest[-1].startswith(alias)) or (fail == "fetch" and rest[0].startswith(alias)):
    sys.exit(1)
if fail == "fetch-code" and rest[0].endswith("/wwv-code.json"):
    sys.exit(1)
path = lambda x: x[len(alias):] if x.startswith(alias) else x
dst = path(rest[-1])
for src in map(path, rest[:-1]):
    if not os.path.exists(src):
        sys.exit(1)
    shutil.copy2(src, dst)
"""


class TestRecordOverSsh(RecordBase):
    """record --ssh: e1 on a tester station over plain ssh and scp, with ssh and scp faked on PATH."""

    def setUp(self):
        super().setUp()
        p = full_profile()
        p["access"]["ssh_host"] = ALIAS
        self.write_profile(p)
        self.bin = os.path.join(self.tmp.name, "bin")
        self.home = os.path.join(self.tmp.name, "station-home")
        os.makedirs(self.bin)
        os.makedirs(self.home)
        for name, body in (("ssh", FAKE_SSH), ("scp", FAKE_SCP)):
            path = os.path.join(self.bin, name)
            with open(path, "w") as f:
                f.write(f"#!{sys.executable} -I\n{body}")
            os.chmod(path, 0o755)
        self.log = os.path.join(self.tmp.name, "calls.log")
        self.env = {"PATH": self.bin + os.pathsep + os.environ.get("PATH", ""), "FAKE_LOG": self.log,
                    "FAKE_HOME": self.home, "FAKE_ALIAS": ALIAS, "FAKE_REPORT": self.report_file(pc_rows()),
                    "FAKE_RC": "0", "FAKE_FAIL": "", "FAKE_RUN_RC": "2", "FAKE_IMPORTS": ""}

    def record_ssh(self, **env):
        lines = []
        with unittest.mock.patch.dict(os.environ, {**self.env, **env}):
            try:
                sc.cmd_record(self.root, LABEL, "pc", out=lines.append, ssh=True, now=NOW, commit="0123456789ab")
            except sc.Refused as e:
                return None, str(e)
        return json.loads(read_text(self.rpath))["rows"], lines

    def calls(self):
        if not os.path.exists(self.log):
            return []
        return [json.loads(x) for x in read_text(self.log).splitlines()]

    def assert_station_clean(self):
        self.assertEqual(os.listdir(self.home), [])
        self.assertEqual(sorted(os.listdir(os.path.join(self.root, LABEL))), ["profile.json", "results.json"])

    def assert_safe_lines(self, calls):
        for c in calls:
            text = " ".join(c)
            self.assertIn("BatchMode=yes", c, c)
            self.assertNotRegex(text, r"\b\d{1,3}(\.\d{1,3}){3}\b|@|\bsudo\b|\bsu\b|\broot\b", c)
            if c[0] == "ssh":
                self.assertEqual(c[1:8], ["-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o",
                                          "ServerAliveInterval=30", ALIAS], c)
                self.assertEqual(len(c), 9, c)  # the alias, then one remote command
            else:
                self.assertEqual(c[1:9], ["-q", "-p", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o",
                                          "ServerAliveInterval=30"], c)
                self.assertEqual(sum(x.startswith(ALIAS + ":") for x in c), 1, c)

    def test_pass(self):
        rows, lines = self.record_ssh()
        self.assertEqual(lines, [f"{LABEL}: scripts/m4_measure.sh --pc on the station over ssh exited 0; "
                                 "headroom pass, time pass, sound_card_clock pass, devices pass"])
        for item in ("headroom", "time", "sound_card_clock", "devices"):
            self.assertEqual((rows[item]["status"], rows[item]["date"], rows[item]["script"], rows[item]["commit"]),
                             ("pass", "2026-12-03", "e1 (scripts/m4_measure.sh --pc)", "0123456789ab"))
        calls = self.calls()
        self.assert_safe_lines(calls)
        self.assertEqual([c[0] for c in calls], ["ssh", "scp", "scp", "ssh", "scp", "ssh"])
        self.assertEqual(calls[0][-1], sc.REMOTE_MAKE)
        remote = calls[-1][-1][len("rm -rf -- "):]
        self.assertRegex(remote, r"^" + re.escape(self.home) + r"/gale-e1\.[A-Za-z0-9]{6}$")
        files = sc.pc_files("scripts/m4_measure.sh")
        self.assertEqual(calls[1][9:], [os.path.join(REPO, "scripts", "m4_measure.sh"), f"{ALIAS}:{remote}/scripts/"])
        self.assertEqual(calls[2][9:], [os.path.join(REPO, f) for f in files[1:]] + [f"{ALIAS}:{remote}/tools/"])
        self.assertEqual(calls[3][-1], f"cd {remote} && scripts/m4_measure.sh --pc --out {remote}/out")
        self.assertEqual(calls[4][9], f"{ALIAS}:{remote}/out/step0-pc.json")
        self.assertEqual(os.path.basename(calls[4][10]), "step0-pc.json")
        self.assertEqual(os.path.dirname(os.path.dirname(calls[4][10])), os.path.join(self.root, LABEL))
        self.assertEqual(calls[-1][-1], f"rm -rf -- {remote}")
        self.assert_station_clean()
        rc, text = self.run_cli("record", LABEL, "pc", "--ssh")
        self.assertEqual(rc, 0, text)

    def run_cli(self, *argv):
        with unittest.mock.patch.dict(os.environ, self.env):
            return self.run(*argv)

    def test_the_copied_files_import_on_their_own(self):
        files = sc.pc_files("scripts/m4_measure.sh")
        for f in ("scripts/m4_measure.sh", "tools/m4_measure.py", "tools/health_sample.py", "tools/rtp_send.py",
                  "tools/gps_pps.py", "tools/sound_card_ppm.py", "tools/station_devices.py", "tools/gale_rx.py",
                  "tools/radio_mode.py", "tools/live_110a.py"):
            self.assertIn(f, files)
        self.assertNotIn("tools/station_char.py", files)
        rows, lines = self.record_ssh(FAKE_IMPORTS="1")
        self.assertIsNotNone(rows, lines)
        self.assert_station_clean()

    def assert_refused_and_clean(self, why, removed=True, **env):
        before = read_text(self.rpath, "rb")
        rows, text = self.record_ssh(**env)
        self.assertIsNone(rows, text)
        self.assertIn(why, text)
        self.assertIn("nothing was recorded", text)
        self.assertEqual(read_text(self.rpath, "rb"), before)
        calls = self.calls()
        self.assert_safe_lines(calls)
        self.assertEqual(calls[-1][-1].startswith("rm -rf -- "), removed, calls[-1])
        self.assert_station_clean()
        os.unlink(self.log)

    def test_the_station_scratch_goes_on_every_failure(self):
        fail = self.report_file(pc_rows(devices={"status": "FAIL", "devices": {}, "why": "x"}))
        os.rename(fail, fail + ".fail")
        self.report_file(pc_rows())  # the passing report, at FAKE_REPORT again
        self.assert_refused_and_clean("exited 2", FAKE_FAIL="run", FAKE_RUN_RC="2")
        self.assert_refused_and_clean("dropped the ssh session", FAKE_FAIL="run", FAKE_RUN_RC="255")
        self.assert_refused_and_clean("copying e1's scripts to the station failed", FAKE_FAIL="copy")
        self.assert_refused_and_clean("wrote no readable step0-pc.json", FAKE_FAIL="fetch")
        self.assert_refused_and_clean("wrote no readable step0-pc.json", FAKE_REPORT="")
        self.assert_refused_and_clean("exited 1 and its report says INCOMPLETE", FAKE_RC="1")
        self.assert_refused_and_clean("exited 0 and its report says FAIL", FAKE_REPORT=fail + ".fail")
        self.assert_refused_and_clean("cannot be reached over ssh (exit 255)", removed=False, FAKE_FAIL="make")

    def test_a_scratch_left_on_the_station_records_nothing(self):
        before = read_text(self.rpath, "rb")
        rows, text = self.record_ssh(FAKE_FAIL="remove")
        self.assertIsNone(rows)
        self.assertEqual(text, "the station's scratch was not removed (ssh exit 1); nothing was recorded")
        self.assertEqual(read_text(self.rpath, "rb"), before)
        self.assertEqual(self.calls()[-1][-1].split()[:3], ["rm", "-rf", "--"])

    def test_the_alias_comes_from_the_profile(self):
        p = full_profile()
        self.write_profile(p)
        rows, text = self.record_ssh()
        self.assertIsNone(rows)
        self.assertIn("access.ssh_host is unknown", text)
        del p["access"]
        self.write_profile(p)  # an instance made before access was in the schema
        self.assertIn("access.ssh_host is unknown", self.record_ssh()[1])
        self.assertEqual(self.calls(), [])
        for bad in ("192.0.2.1", "user@tester-example", "tester.example.net", "-oProxyCommand=x"):
            with self.assertRaises(sc.Refused):
                sc.ssh_runner(bad)
        rc, text = self.run_cli("record", LABEL, "pc", "--ssh", "--from", self.env["FAKE_REPORT"])
        self.assertEqual(rc, 2)
        self.assertEqual(self.calls(), [])

    def test_the_alias_is_private(self):
        rc, out = self.run_cli("show", LABEL)
        self.assertEqual(rc, 0)
        self.assertIn("access.ssh_host: recorded", out)
        self.assertNotIn(ALIAS, out)
        self.assertEqual(sc.unsafe(f"host {ALIAS}", json.loads(read_text(os.path.join(self.root, LABEL,
                                                                                       "profile.json")))),
                         "a private profile value")
        self.assertEqual(self.run_cli("set", LABEL, "access.ssh_host", "tester-other"),
                         (0, f"{LABEL}: access.ssh_host recorded"))
        for bad in ("192.0.2.1", "user@host", "host.example.net", "Tester"):
            rc, out = self.run_cli("set", LABEL, "access.ssh_host", bad)
            self.assertEqual(rc, 2, bad)
            self.assertNotIn(bad, out)
        p = json.loads(read_text(os.path.join(self.root, LABEL, "profile.json")))
        del p["access"]
        self.write_profile(p)
        self.assertIn("access.ssh_host: unknown", self.run_cli("show", LABEL)[1])
        self.assertEqual(self.run_cli("set", LABEL, "access.ssh_host", ALIAS)[0], 0)
        p = json.loads(read_text(os.path.join(self.root, LABEL, "profile.json")))
        self.assertEqual(p["access"], {"ssh_host": ALIAS})


# ---------------------------------------------------------------- record rx: an RTL-SDR station, stock tools

def rtl_profile():
    """A receive-only Raspberry Pi with an RTL-SDR, no radio and no sound card: KZ8C's kind of station, as NOCALL."""
    p = sc.blank_profile(sc.template("profile.schema.json"), LABEL)
    p.update(call="NOCALL")
    p["approval"]["state"] = "approved"
    p["pc"].update(kind="raspberry-pi", arch="aarch64", data_store="no")
    p["time"].update(sync="ntp", gps_pps="none")
    p["sound_card"].update(kind="none", receive_stream="none")
    p["cat"]["interface"] = "none"
    p["ptt"]["method"] = "none"
    p["radio"].update(family="none", data_file="none")
    p["receiver"]["kind"] = "rtl-sdr"
    p["tuner"]["kind"] = "none"
    p["power"]["ups"] = "none"
    p["access"]["ssh_host"] = ALIAS
    return p


def quantize(z):
    """Complex samples in counts about the middle, as rtl_sdr's interleaved u8."""
    import numpy as np
    out = np.empty(2 * len(z), dtype=np.uint8)
    out[0::2] = np.clip(np.round(127.5 + z.real), 0, 255)
    out[1::2] = np.clip(np.round(127.5 + z.imag), 0, 255)
    return out


def noise(n, sigma, seed):
    import numpy as np
    rng = np.random.default_rng(seed)
    return (rng.standard_normal(n) + 1j * rng.standard_normal(n)) * (sigma / np.sqrt(2))


def cu8_clean(n, seed=1):
    return quantize(noise(n, 15.0, seed))


def cu8_clipped(n, rate=sc.RX_OVERLOAD_RATE, seed=2):
    import numpy as np
    t = np.arange(n) / rate
    return quantize(noise(n, 15.0, seed) + 180.0 * np.exp(2j * np.pi * 123_000 * t))


def cu8_wwv(n, rate=sc.RX_WWV_RATE, ticks=True, amp=12.0, sigma=6.0, error_hz=37.0, seed=3):
    """A WWV-like carrier RX_WWV_OFFSET_HZ under the tuning (and error_hz off, a dongle's crystal), AM with the
    5 ms 1000 Hz second tick, in noise."""
    import numpy as np
    t = np.arange(n) / rate
    env = np.ones(n)
    if ticks:
        phase = (t + 0.3) % 1.0
        on = phase < 0.005
        env[on] += 0.9 * np.sin(2 * np.pi * 1000.0 * phase[on])
    carrier = amp * env * np.exp(2j * np.pi * (-sc.RX_WWV_OFFSET_HZ + error_hz) * t)
    return quantize(carrier + noise(n, sigma, seed))


def cu8_noise(n, seed=4):
    return quantize(noise(n, 6.0, seed))


def as_pairs(raw):
    return raw.reshape(-1, 2)


RTL_TEST_V3 = """Found 1 device(s):
  0:  Realtek, RTL2838UHIDIR, SN: 00000001

Using device 0: Generic RTL2832U OEM
Found Rafael Micro R820T tuner
Supported gain values (29): 0.0 0.9 1.4 2.7 3.7 7.7 8.7 12.5 14.4 15.7 16.6 19.7 20.7 22.9 25.4 28.0 29.7 32.8 33.8 36.4 37.2 38.6 40.2 42.1 43.4 43.9 44.5 48.0 49.6
[R82XX] PLL not locked!
Sampling at 2048000 S/s.
No E4000 tuner found, aborting.
"""
RTL_TEST_V4 = """Found 1 device(s):
  0:  RTLSDRBlog, Blog V4, SN: A1B2C3D4E5F6

Using device 0: Generic RTL2832U OEM
Found Rafael Micro R828D tuner
RTL-SDR Blog V4 Detected
Supported gain values (29): 0.0 0.9 1.4 2.7
Sampling at 2048000 S/s.
No E4000 tuner found, aborting.
"""
RTL_TEST_E4000 = RTL_TEST_V3.replace("Rafael Micro R820T", "Elonics E4000")
RTL_TEST_NONE = "No supported devices found.\n"
RTL_TEST_BUSY = """Found 1 device(s):
  0:  Realtek, RTL2838UHIDIR, SN: 00000001

Using device 0: Generic RTL2832U OEM
usb_claim_interface error -6
Failed to open rtlsdr device #0.
"""
SERIALS = ("00000001", "A1B2C3D4E5F6")
USAGE_Q = """rtl_sdr, an I/Q recorder for RTL2832 based DVB-T receivers

Usage:\t -f frequency_to_tune_to [Hz]
\t[-s samplerate (default: 2048000 Hz)]
\t[-d device_index or serial (default: 0)]
\t[-g gain (default: 0 for auto)]
\t[-p ppm_error (default: 0)]
\t[-b output_block_size (default: 16 * 16384)]
\t[-n number of samples to read (default: 0, infinite)]
\t[-S force sync output (default: async)]
\t[-D direct_sampling_mode (default: 0, 1 = I, 2 = Q)]
\tfilename (a '-' dumps samples to stdout)
"""
USAGE_NO_D = "\n".join(x for x in USAGE_Q.splitlines() if "-D" not in x) + "\n"
# osmocom rtl-sdr 2.0.2's own text (src/rtl_sdr.c:49-59), as Debian's 2.0.2-2 prints it: -D takes no value, mode 2
USAGE_OSMOCOM = USAGE_Q.replace("\t[-D direct_sampling_mode (default: 0, 1 = I, 2 = Q)]\n",
                                "\t[-D enable direct sampling (default: off)]\n")

# rtl_test and rtl_sdr for the fake station: they log their argv beside ssh's and scp's. rtl_test prints
# FAKE_RTL_TEST's text and exits FAKE_RTL_TEST_RC. rtl_sdr -h prints FAKE_RTL_USAGE's text; a capture writes the
# fixture FAKE_CU8 maps its -f to (a JSON object), its first -n samples, and exits FAKE_RTL_SDR_RC.
FAKE_RTL_TEST = r"""
import json, os, sys
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(json.dumps(["rtl_test", *sys.argv[1:]]) + "\n")
with open(os.environ["FAKE_RTL_TEST"]) as f:
    sys.stderr.write(f.read())
sys.exit(int(os.environ.get("FAKE_RTL_TEST_RC", "0")))
"""
FAKE_RTL_SDR = r"""
import json, os, sys
argv = sys.argv[1:]
if argv == ["-h"]:
    with open(os.environ["FAKE_RTL_USAGE"]) as f:
        sys.stderr.write(f.read())
    sys.exit(1)
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(json.dumps(["rtl_sdr", *argv]) + "\n")
with open(os.environ["FAKE_RTL_USAGE"]) as f:
    usage = f.read()
# getopt as the usage says: osmocom's -D takes no value, a tool showing a mode takes one; the first operand is the
# file (glibc permutes, so a stray value before it becomes the file name, as on the real tool)
takes = {"-f", "-s", "-n", "-d", "-g", "-p", "-b"} | ({"-D"} if "1 = I, 2 = Q" in usage else set())
flags = {"-S"} | ({"-D"} if "-D enable direct sampling" in usage else set())
opt, files, i = {}, [], 0
while i < len(argv):
    if argv[i] in takes:
        opt[argv[i]] = argv[i + 1]
        i += 2
    elif argv[i] in flags:
        opt[argv[i]] = True
        i += 1
    elif argv[i].startswith("-") and argv[i] != "-":
        sys.exit(1)
    else:
        files.append(argv[i])
        i += 1
src = json.loads(os.environ["FAKE_CU8"])[opt["-f"]]
with open(src, "rb") as a, open(files[0], "wb") as b:
    b.write(a.read(2 * int(opt["-n"])))
sys.exit(int(os.environ.get("FAKE_RTL_SDR_RC", "0")))
"""


RTL_FM_USAGE = """rtl_fm, a simple narrow band FM demodulator for RTL2832 based DVB-T receivers

Use:\trtl_fm -f freq [-options] [filename]
\t-f frequency_to_tune_to [Hz]
\t[-M modulation (default: fm)]
\t    fm, wbfm, raw, am, usb, lsb
\t[-s sample_rate (default: 24k)]
\t[-E enable_option (default: none)]
\t    edge:   enable lower edge tuning
\t    dc:     enable dc blocking filter
\t    deemp:  enable de-emphasis filter
\t    direct: enable direct sampling 1 (usually I)
\t    direct2: enable direct sampling 2 (usually Q)
\t    offset: enable offset tuning
\tfilename ('-' means stdout)
"""
RTL_FM_USAGE_NO_Q = "\n".join(x for x in RTL_FM_USAGE.splitlines() if "direct2" not in x) + "\n"

# rtl_fm and date for the fake station. rtl_fm -h prints FAKE_FM_USAGE's text; a capture logs its argv, writes the
# s16 audio file FAKE_S16 to its file argument (stdout for -) and exits FAKE_RTL_FM_RC (124: timeout ended it, as on
# the station).
# date logs its argv and prints the next of FAKE_DATES (comma separated), counting in the file FAKE_DATE_N.
FAKE_RTL_FM = r"""
import json, os, shutil, sys
argv = sys.argv[1:]
if argv == ["-h"]:
    with open(os.environ["FAKE_FM_USAGE"]) as f:
        sys.stderr.write(f.read())
    sys.exit(1)
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(json.dumps(["rtl_fm", *argv]) + "\n")
if argv[-1] == "-":
    with open(os.environ["FAKE_S16"], "rb") as f:
        shutil.copyfileobj(f, sys.stdout.buffer)
    sys.stdout.flush()
else:
    shutil.copyfile(os.environ["FAKE_S16"], argv[-1])
sys.exit(int(os.environ.get("FAKE_RTL_FM_RC", "124")))
"""
FAKE_DATE = r"""
import json, os, sys
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(json.dumps(["date", *sys.argv[1:]]) + "\n")
n = os.environ["FAKE_DATE_N"]
i = int(open(n).read()) if os.path.exists(n) else 0
with open(n, "w") as f:
    f.write(str(i + 1))
vals = os.environ["FAKE_DATES"].split(",")
print(vals[min(i, len(vals) - 1)])
"""


def code_doc(**kw):
    """A decoder result as tools/wwv_timecode.py writes one: decoded, the clock 20 ms ahead, 200 ms uncertain."""
    doc = {"format": 1, "audio_s": 124.5, "contrast_db": 30.0, "decoded": True, "why": None, "check": None,
           "frame": {"year": 2026, "day": 340, "hour": 0, "minute": 0, "dut1_tenths": -3, "dst": "standard time",
                     "leap_second_warning": False},
           "frames_decoded": 1, "ticks": 110,
           "clock": {"station_minus_wwv_ms": 20.0, "uncertainty_ms": 200.0, "rate_ppm": 0.0,
                     "bracket": "start-stop"}}
    doc.update(kw)
    return doc


class TestRxAnalysis(unittest.TestCase):
    """The analysis saga runs on the captures, on synthetic CU8 made here."""

    def test_full_scale(self):
        n = sc.rx_samples(sc.RX_OVERLOAD_S, sc.RX_OVERLOAD_RATE)
        clean = sc.full_scale_fraction(as_pairs(cu8_clean(n)), sc.RX_OVERLOAD_RATE)
        clipped = sc.full_scale_fraction(as_pairs(cu8_clipped(n)), sc.RX_OVERLOAD_RATE)
        self.assertLessEqual(clean, sc.RX_FULL_SCALE_MAX)
        self.assertEqual(clean, 0.0)
        self.assertGreater(clipped, 0.1)

    def test_settling_samples_are_dropped(self):
        import numpy as np
        n = sc.rx_samples(sc.RX_OVERLOAD_S, sc.RX_OVERLOAD_RATE)
        raw = as_pairs(cu8_clean(n)).copy()
        raw[:int(sc.RX_SETTLE_S * sc.RX_OVERLOAD_RATE)] = 255
        self.assertEqual(sc.full_scale_fraction(raw, sc.RX_OVERLOAD_RATE), 0.0)
        raw[-10:] = np.array([0, 128], dtype=np.uint8)
        self.assertAlmostEqual(sc.full_scale_fraction(raw, sc.RX_OVERLOAD_RATE), 10 / (n - sc.RX_SETTLE_S * sc.RX_OVERLOAD_RATE))

    def test_wwv_carrier_and_ticks(self):
        n = sc.rx_samples(sc.RX_WWV_S, sc.RX_WWV_RATE)
        snr, ticks = sc.wwv_measure(as_pairs(cu8_wwv(n)), sc.RX_WWV_RATE)
        self.assertGreater(snr, sc.RX_WWV_MIN_SNR_DB + 10)
        self.assertTrue(ticks)

    def test_wwv_carrier_without_ticks(self):
        n = sc.rx_samples(sc.RX_WWV_S, sc.RX_WWV_RATE)
        snr, ticks = sc.wwv_measure(as_pairs(cu8_wwv(n, ticks=False)), sc.RX_WWV_RATE)
        self.assertGreater(snr, sc.RX_WWV_MIN_SNR_DB)
        self.assertFalse(ticks)

    def test_noise_only_is_not_heard(self):
        n = sc.rx_samples(sc.RX_WWV_S, sc.RX_WWV_RATE)
        for seed in (4, 5, 6):
            snr, _ = sc.wwv_measure(as_pairs(cu8_noise(n, seed)), sc.RX_WWV_RATE)
            self.assertLess(snr, sc.RX_WWV_MIN_SNR_DB / 2, seed)

    def test_a_carrier_off_the_search_window_is_not_wwv(self):
        n = sc.rx_samples(sc.RX_WWV_S, sc.RX_WWV_RATE)
        snr, _ = sc.wwv_measure(as_pairs(cu8_wwv(n, error_hz=4000.0)), sc.RX_WWV_RATE)
        self.assertLess(snr, sc.RX_WWV_MIN_SNR_DB)

    def test_tuner_parse_keeps_no_serial(self):
        self.assertEqual(sc.rx_tuner(RTL_TEST_V3), ("Rafael Micro 820T", False, 1))
        self.assertEqual(sc.rx_tuner(RTL_TEST_V4), ("Rafael Micro 828D", True, 1))
        self.assertEqual(sc.rx_tuner(RTL_TEST_NONE), (None, False, 0))
        for v in sc.TUNERS.values():
            self.assertIsNone(sc.unsafe(v, rtl_profile()), v)

    def test_hf_path(self):
        self.assertEqual(sc.rx_hf_path("Rafael Micro 820T", False, USAGE_Q), (["-D", "2"], "direct sampling, Q branch"))
        self.assertIsNone(sc.rx_hf_path("Rafael Micro 820T", False, USAGE_NO_D)[0])
        self.assertEqual(sc.rx_hf_path("Rafael Micro 820T", False, USAGE_OSMOCOM), (["-D"], "direct sampling, Q branch"))
        self.assertEqual(sc.rx_hf_path("Rafael Micro 820T", False, "\t[-D enable direct sampling (default: off)]\n"),
                         (["-D"], "direct sampling, Q branch"))
        self.assertIsNone(sc.rx_hf_path("Rafael Micro 820T", False, "\t[-S force sync output (default: async)]\n")[0])
        self.assertEqual(sc.rx_hf_path("Rafael Micro 828D", True, ""), ([], "the V4's own upconverter"))
        self.assertIsNone(sc.rx_hf_path("Rafael Micro 828D", False, USAGE_Q)[0])
        self.assertIsNone(sc.rx_hf_path("Elonics E4000", False, USAGE_Q)[0])

    def test_rtl_fm_flags(self):
        self.assertEqual(sc.rx_fm_flags([], ""), [])
        self.assertEqual(sc.rx_fm_flags(["-D", "2"], RTL_FM_USAGE), ["-E", "direct2"])
        self.assertEqual(sc.rx_fm_flags(["-D"], RTL_FM_USAGE), ["-E", "direct2"])  # osmocom rtl_sdr's bare -D
        self.assertEqual(sc.rx_fm_flags(["-D", "2"], USAGE_Q), ["-D", "2"])  # an rtl_fm with rtl_sdr's -D
        self.assertIsNone(sc.rx_fm_flags(["-D", "2"], RTL_FM_USAGE_NO_Q))

    def test_time_code_threshold(self):
        """Pass within the bracket's half-width plus RX_CODE_MARGIN_MS, either sign; fail past it."""
        limit = 200.0 + sc.RX_CODE_MARGIN_MS
        for diff, status in ((20.0, "pass"), (limit, "pass"), (-limit, "pass"), (limit + 0.5, "fail"),
                             (-limit - 0.5, "fail"), (-2000.0, "fail")):
            st, res = sc.rx_code_results("mid", code_doc(clock={"station_minus_wwv_ms": diff, "uncertainty_ms": 200.0,
                                                                "rate_ppm": 1.0, "bracket": "start-stop"}))
            self.assertEqual(st, status, diff)
            v = dict(res)
            self.assertEqual((v["WWV station clock limit, ms"], v["WWV station minute matches"]), ("250", "yes"))
        st, res = sc.rx_code_results("mid", code_doc(clock={"station_minus_wwv_ms": 3.6e6, "uncertainty_ms": 200.0,
                                                            "rate_ppm": 1.0, "bracket": "first-bytes"}))
        v = dict(res)
        self.assertEqual((st, v["WWV station clock minus WWV, s"], v["WWV station minute matches"]),
                         ("fail", "3600", "no"))  # a clock an hour out: in seconds, which the screen lets through
        for lab, val in res:
            self.assertIsNone(sc.unsafe(lab, rtl_profile()), lab)
            self.assertIsNone(sc.unsafe(val, rtl_profile()), val)

    def test_time_code_result_is_checked(self):
        self.assertIsNotNone(sc.rx_code_result(code_doc()))
        self.assertIsNotNone(sc.rx_code_result(code_doc(decoded=False, why="weak", frame=None, clock=None)))
        self.assertIsNotNone(sc.rx_code_result(code_doc(why="ticks", clock=None)))
        for bad in ({"format": 2}, {"why": "a call, NOCALL"}, {"check": "x"}, {"decoded": "yes"},
                    {"frame": {"year": 2026}}, {"decoded": False, "why": None, "frame": None, "clock": None},
                    {"decoded": False, "why": "weak", "clock": None},
                    {"clock": {"station_minus_wwv_ms": float("nan"), "uncertainty_ms": 1.0, "rate_ppm": 0.0,
                               "bracket": "start-stop"}},
                    {"clock": {"station_minus_wwv_ms": 1.0, "uncertainty_ms": -1.0, "rate_ppm": 0.0,
                               "bracket": "start-stop"}},
                    {"clock": {"station_minus_wwv_ms": 1.0, "uncertainty_ms": 1.0, "rate_ppm": 0.0,
                               "bracket": "a guess"}},
                    {"clock": {"station_minus_wwv_ms": 1.0, "uncertainty_ms": 1.0, "rate_ppm": 0.0}},
                    {"clock": None}, {"ticks": -1}, {"audio_s": "124"}):
            self.assertIsNone(sc.rx_code_result(code_doc(**bad)), bad)
        self.assertIsNone(sc.rx_code_result([]))
        fr = dict(code_doc()["frame"], dst="summer")
        self.assertIsNone(sc.rx_code_result(code_doc(frame=fr)))


# record rx and record scan free the dongle: a long-running scanner (tools/tester_scan.py) is stopped before and
# started after. The station's ~/ale-scan here holds a stand-in run.sh that takes run.lock and sleeps, started and
# stopped by tester_scan's own START and STOP, which the fake ssh runs with bash in the station's home.
PAUSE_RUN_SH = """#!/bin/bash
cd "$HOME/ale-scan" || exit 1
exec 9>run.lock
flock -n 9 || exit 0
exec sleep 120
"""


class ScannerPause:
    """Mixed into TestRecordRx and TestRecordScan: each runs these with its own record (record_it)."""

    def all_calls(self):
        return [json.loads(x) for x in read_text(self.log).splitlines()] if os.path.exists(self.log) else []

    def calls(self):
        """The record's own steps: the pause around them, tester_scan's STOP and START, is this class's."""
        return [c for c in self.all_calls() if not (c[0] == "ssh" and c[-1] in (ts.STOP, ts.START))]

    def bash(self, cmd):
        return subprocess.run(["bash", "-c", cmd], env=dict(os.environ, HOME=self.home), stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=60)

    def holders(self):
        """The pids that hold the station's run.lock open."""
        lock = os.path.join(self.home, "ale-scan", "run.lock")
        found = set()
        for pid in filter(str.isdigit, os.listdir("/proc")):
            try:
                fds = os.listdir(f"/proc/{pid}/fd")
            except OSError:
                continue
            for fd in fds:
                try:
                    if os.readlink(f"/proc/{pid}/fd/{fd}") == lock:
                        found.add(int(pid))
                except OSError:
                    pass
        return found

    def running_scanner(self):
        d = os.path.join(self.home, "ale-scan")
        os.makedirs(d)
        for name, body in (("run.sh", PAUSE_RUN_SH), ("ale-scan", "#!/bin/sh\nexit 0\n")):
            with open(os.path.join(d, name), "w") as f:
                f.write(body)
            os.chmod(os.path.join(d, name), 0o755)
        self.addCleanup(lambda: self.bash(ts.STOP))
        p = self.bash(ts.START)
        self.assertEqual((p.returncode, p.stdout.strip()), (0, "started"), p.stderr)
        held = self.holders()
        self.assertTrue(held)
        return held

    def pause_ssh(self):
        return [c[-1] for c in self.all_calls() if c[0] == "ssh" and c[-1] != sc.SCAN_ARCH_PROBE]

    STOPPED = f"{LABEL}: the station's long-running scanner was running: stopped it for this run (tools/tester_scan.py stop)"
    RESTARTED = f"{LABEL}: restarted the station's long-running scanner (tools/tester_scan.py start)"

    def test_pause_a_running_scanner_is_stopped_first_and_started_last(self):
        before = self.running_scanner()
        res, lines = self.record_it()
        self.assertIsNotNone(res, lines)
        ssh = self.pause_ssh()
        self.assertEqual((ssh[0], ssh[-1], ssh.count(ts.STOP), ssh.count(ts.START)), (ts.STOP, ts.START, 1, 1))
        self.assertTrue(ssh[-2].startswith("rm -rf -- "), ssh[-2])  # the measurement and its cleanup came between
        self.assertEqual(lines[:2], [self.STOPPED, self.RESTARTED])  # then the record's own line
        after = self.holders()
        self.assertTrue(after)
        self.assertFalse(after & before)  # the old runner is gone; a new one holds the lock

    def test_pause_a_failed_measurement_still_restarts_the_scanner(self):
        self.running_scanner()
        res, text = self.record_it(FAKE_FAIL="fetch")
        self.assertIsNone(res)
        self.assertIn("nothing was recorded", text)
        self.assertEqual(self.pause_ssh()[-1], ts.START)
        self.assertTrue(self.holders())

    def test_pause_none_when_no_scanner_is_installed(self):
        res, lines = self.record_it()
        self.assertIsNotNone(res, lines)
        self.assertFalse([x for x in lines if "long-running" in x])
        ssh = self.pause_ssh()
        self.assertEqual(ssh[0], ts.STOP)
        self.assertNotIn(ts.START, ssh)
        self.assertEqual(os.listdir(self.home), [])

    def test_pause_a_scanner_that_cannot_be_stopped_refuses_the_run(self):
        res, text = self.record_it(FAKE_FAIL="stop-unreachable")
        self.assertIsNone(res)
        self.assertIn("the station cannot be reached over ssh (exit 255); nothing was recorded", text)
        self.assertEqual(self.pause_ssh(), [ts.STOP])
        self.assertEqual([c for c in self.all_calls() if c[0] != "ssh"], [])

    def test_pause_a_failed_restart_is_said(self):
        self.running_scanner()
        with unittest.mock.patch.object(ts, "START", "echo nope; exit 4"):
            res, lines = self.record_it()
        self.assertIsNotNone(res, lines)
        self.assertEqual(lines[0], self.STOPPED)
        self.assertEqual(lines[1], f"{LABEL}: the station's long-running scanner was NOT restarted: the long-running "
                                    f"scanner is not installed on the station; run tools/tester_scan.py start {LABEL}")
        self.assertFalse(self.holders())


class TestRecordRx(ScannerPause, RecordBase):
    """record LABEL rx --ssh, with ssh, scp, rtl_test and rtl_sdr faked on PATH under .t/."""

    @classmethod
    def setUpClass(cls):
        os.makedirs(SCRATCH, exist_ok=True)
        cls.fx = tempfile.TemporaryDirectory(dir=SCRATCH, prefix="rx-fixtures-")
        no = sc.rx_samples(sc.RX_OVERLOAD_S, sc.RX_OVERLOAD_RATE)
        nw = sc.rx_samples(sc.RX_WWV_S, sc.RX_WWV_RATE)
        cls.cu8 = {}
        for name, raw in (("clean", cu8_clean(no)), ("clipped", cu8_clipped(no)), ("wwv", cu8_wwv(nw)),
                          ("wwv-no-ticks", cu8_wwv(nw, ticks=False, seed=7)), ("noise", cu8_noise(nw)),
                          ("short", cu8_noise(nw)[:1000])):
            path = os.path.join(cls.fx.name, name + ".cu8")
            raw.tofile(path)
            cls.cu8[name] = path
        cls.s16 = {}
        for name, raw in (("good", twt.wwv_s16(twt.BEFORE_ONE)), ("weak", twt.wwv_s16(twt.BEFORE_ONE, sigma=3.0)),
                          ("corrupt", twt.wwv_s16(twt.BEFORE_ONE, corrupt={twt.utc(2026, 12, 6, 0, 0): {45: "1"}}))):
            path = os.path.join(cls.fx.name, name + ".s16")
            with open(path, "wb") as f:
                f.write(raw)
            cls.s16[name] = path

    @classmethod
    def tearDownClass(cls):
        cls.fx.cleanup()

    def setUp(self):
        super().setUp()
        self.write_profile(rtl_profile())
        self.bin = os.path.join(self.tmp.name, "bin")
        self.home = os.path.join(self.tmp.name, "station-home")
        os.makedirs(self.bin)
        os.makedirs(self.home)
        for name, body in (("ssh", FAKE_SSH), ("scp", FAKE_SCP), ("rtl_test", FAKE_RTL_TEST),
                           ("rtl_sdr", FAKE_RTL_SDR), ("rtl_fm", FAKE_RTL_FM), ("date", FAKE_DATE)):
            path = os.path.join(self.bin, name)
            with open(path, "w") as f:
                f.write(f"#!{sys.executable} -I\n{body}")
            os.chmod(path, 0o755)
        self.log = os.path.join(self.tmp.name, "calls.log")
        self.env = {"PATH": self.bin + os.pathsep + os.environ.get("PATH", ""), "FAKE_LOG": self.log,
                    "FAKE_HOME": self.home, "FAKE_ALIAS": ALIAS, "FAKE_FAIL": "", "FAKE_RTL_TEST_RC": "0",
                    "FAKE_RTL_SDR_RC": "0", "FAKE_RTL_FM_RC": "124", "TMPDIR": self.tmp.name}
        self.station(RTL_TEST_V3, USAGE_Q)
        self.captures("clean", "wwv", "wwv", "wwv")
        self.time_code("good", 0.020)

    FIRST_LATE_S = 0.012   # rtl_fm's first bytes stamped 12 ms after the first sample: inside RX_FIRST_LAG_S

    def time_code(self, audio, offset_s, stamped=True):
        """The rtl_fm audio the station captures, and its clock offset_s ahead of WWV as received: date's answers in
        the order the capture asks, before, at the first bytes (empty when not stamped), after."""
        self.env["FAKE_S16"] = self.s16[audio]
        n = os.path.getsize(self.s16[audio]) // 2
        before, after = twt.bracket(twt.BEFORE_ONE, n, offset_s)
        first = f"{twt.BEFORE_ONE + offset_s + self.FIRST_LATE_S:.9f}" if stamped else ""
        self.env["FAKE_DATES"] = ",".join((f"{before:.9f}", first, f"{after:.9f}"))
        self.env["FAKE_DATE_N"] = os.path.join(self.tmp.name, "date-n")
        if os.path.exists(self.env["FAKE_DATE_N"]):
            os.unlink(self.env["FAKE_DATE_N"])

    def station(self, rtl_test, usage, fm_usage=RTL_FM_USAGE):
        for key, text in (("FAKE_RTL_TEST", rtl_test), ("FAKE_RTL_USAGE", usage), ("FAKE_FM_USAGE", fm_usage)):
            path = os.path.join(self.tmp.name, key.lower())
            with open(path, "w") as f:
                f.write(text)
            self.env[key] = path

    def captures(self, overload, low, mid, high):
        tunes = [sc.RX_OVERLOAD_HZ] + [hz + sc.RX_WWV_OFFSET_HZ for _, hz in sc.RX_WWV]
        self.env["FAKE_CU8"] = json.dumps({str(t): self.cu8[n] for t, n in zip(tunes, (overload, low, mid, high))})

    def record_it(self, **env):
        return self.record_rx(**env)

    def record_rx(self, **env):
        lines = []
        with unittest.mock.patch.dict(os.environ, {**self.env, **env}):
            try:
                sc.cmd_record(self.root, LABEL, "rx", out=lines.append, ssh=True, now=NOW, commit="0123456789ab")
            except sc.Refused as e:
                return None, str(e)
        return json.loads(read_text(self.rpath))["rows"], lines

    def assert_clean(self):
        self.assertEqual(os.listdir(self.home), [])
        self.assertEqual(sorted(os.listdir(os.path.join(self.root, LABEL))), ["profile.json", "results.json"])

    def values(self, row):
        return {r["label"]: r["value"] for r in row["results"]}

    def assert_private(self):
        text = read_text(self.rpath)
        for s in SERIALS + (ALIAS, "NOCALL"):
            self.assertNotIn(s, text)
        for row in json.loads(text)["rows"].values():
            for r in row["results"]:
                self.assertIsNone(sc.unsafe(r["label"], rtl_profile()), r)
                self.assertIsNone(sc.unsafe(r["value"], rtl_profile()), r)
                self.assertNotRegex(r["value"], r"\.\d{3,}")  # at most two decimals, as num() writes them

    def test_v3_direct_sampling_pass(self):
        rows, lines = self.record_rx()
        self.assertEqual(lines, [f"{LABEL}: rtl_test, rtl_sdr on the station over ssh; "
                                 "devices pass, sdr_overload pass, time pass"])
        dev, ovl, tim = rows["devices"], rows["sdr_overload"], rows["time"]
        self.assertEqual(self.values(dev), {"RTL-SDR answers": "yes", "RTL-SDR tuner": "Rafael Micro 820T",
                                            "RTL-SDR HF path": "direct sampling, Q branch",
                                            "RTL-SDR verdict": "pass"})
        v = self.values(ovl)
        self.assertEqual((v["RTL-SDR samples at full scale, per million"], v["RTL-SDR limit, per million"],
                          v["RTL-SDR capture, s"]), ("0", "100", "1.5"))
        v = self.values(tim)
        self.assertEqual(v["WWV heard"], "on 3 of 3")
        for name in ("low", "mid", "high"):
            self.assertGreater(float(v[f"WWV {name} carrier to noise, dB"]), sc.RX_WWV_MIN_SNR_DB)
            self.assertEqual(v[f"WWV {name} ticks"], "yes")
        self.assertEqual(v["WWV verdict"], "pass")
        # the time code, on the first of three bands heard alike: decoded on the station, the clock 20 ms ahead
        self.assertEqual({k: v[k] for k in v if k.startswith(("WWV time", "WWV station", "WWV DUT1", "WWV daylight",
                                                               "WWV leap"))},
                         {"WWV time band": "low", "WWV time decoded": "yes", "WWV time, UTC": "2026-340 00:00",
                          "WWV time code contrast, dB": v["WWV time code contrast, dB"],
                          "WWV time frames decoded": "1", "WWV DUT1, s": "-0.3", "WWV daylight saving": "standard time",
                          "WWV leap second warning": "no",
                          "WWV station clock minus WWV, ms": v["WWV station clock minus WWV, ms"],
                          "WWV station clock uncertainty, ms": v["WWV station clock uncertainty, ms"],
                          "WWV station clock timed from": "rtl_fm's first output",
                          "WWV station clock limit, ms": v["WWV station clock limit, ms"],
                          "WWV station minute matches": "yes", "WWV time ticks used": v["WWV time ticks used"]})
        u = 1000 * sc.RX_FIRST_LAG_S / 2   # about 12 ms
        self.assertAlmostEqual(float(v["WWV station clock uncertainty, ms"]), u, delta=0.1)
        self.assertAlmostEqual(float(v["WWV station clock limit, ms"]), u + sc.RX_CODE_MARGIN_MS, delta=0.1)
        self.assertAlmostEqual(float(v["WWV station clock minus WWV, ms"]),
                               20.0 + 1000 * self.FIRST_LATE_S - u, delta=1.0)
        self.assertGreater(float(v["WWV time code contrast, dB"]), 20)
        self.assertGreater(int(v["WWV time ticks used"]), 100)
        for row in (dev, ovl, tim):
            self.assertEqual((row["date"], row["script"], row["commit"]),
                             ("2026-12-04", f"rx (python3 -I {sc.RX_SCRIPT})", "0123456789ab"))
        calls = self.calls()
        ssh = [c for c in calls if c[0] == "ssh"]
        cmds = [c[-1] for c in ssh]
        for c in ssh:
            self.assertEqual(c[1:8], ["-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o",
                                      "ServerAliveInterval=30", ALIAS])
            self.assertEqual(len(c), 9)
        self.assertEqual(cmds[:3], [sc.RX_TEST, sc.RX_USAGE, sc.RX_REMOTE_MAKE])
        remote = cmds[-1][len("rm -rf -- "):]
        self.assertRegex(remote, r"^" + re.escape(self.home) + r"/gale-rx\.[A-Za-z0-9]{6}$")
        self.assertEqual(cmds[3], f"timeout 30 rtl_sdr -D 2 -f 7150000 -s 2048000 -n 3584000 {remote}/overload.cu8")
        self.assertEqual(cmds[4:7], [f"timeout 30 rtl_sdr -D 2 -f {f} -s 250000 -n 1812500 {remote}/wwv-{n}.cu8"
                                     for f, n in ((5020000, "low"), (10020000, "mid"), (15020000, "high"))])
        self.assertEqual(cmds[7], "rtl_fm -h 2>&1 || true")
        self.assertEqual(cmds[8], "t0=$(date -u +%s.%N); { timeout 125 rtl_fm -E direct2 -M am -f 5000000 -s 8000 -; "
                                  f"echo $? > {remote}/wwv-code.rc; }} 2>/dev/null | "
                                  f"{{ dd bs=1 count=2 status=none; date -u +%s.%N > {remote}/wwv-code.first; cat; }} "
                                  f"> {remote}/wwv-code.s16; t1=$(date -u +%s.%N); rc=$(cat {remote}/wwv-code.rc); "
                                  f"tf=$(cat {remote}/wwv-code.first); "
                                  f'printf "%s %s %s %s\\n" "$t0" "$rc" "$t1" "$tf" | tee {remote}/wwv-code.when')
        self.assertEqual(cmds[9], f"python3 -I {remote}/wwv_timecode.py --audio {remote}/wwv-code.s16 --rate 8000 "
                                  f"--when {remote}/wwv-code.when --out {remote}/wwv-code.json --first-lag-ms 23.13")
        self.assertEqual(len(cmds), 11)
        scp = [c for c in calls if c[0] == "scp"]
        self.assertEqual(len(scp), 3)
        self.assertEqual(scp[1][9:], [os.path.join(sc.REPO, "tools", "wwv_timecode.py"), f"{ALIAS}:{remote}/"])
        self.assertEqual(scp[2][9], f"{ALIAS}:{remote}/wwv-code.json")
        self.assertEqual(scp[2][10], scp[0][13])
        self.assertFalse([c for c in scp if any(".s16" in a or ".when" in a for a in c)])  # the audio stays there
        self.assertEqual(scp[0][1:9], ["-q", "-p", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o",
                                       "ServerAliveInterval=30"])
        self.assertEqual(scp[0][9:13], [f"{ALIAS}:{remote}/{n}.cu8" for n in ("overload", "wwv-low", "wwv-mid",
                                                                             "wwv-high")])
        self.assertEqual(os.path.dirname(scp[0][13].rstrip("/")), os.path.join(self.root, LABEL))
        self.assertEqual([c[0] for c in calls if c[0].startswith("rtl") or c[0] == "date"],
                         ["rtl_test"] + ["rtl_sdr"] * 4 + ["date", "rtl_fm", "date", "date"])
        self.assertEqual([c for c in calls if c[0] == "date"], [["date", "-u", "+%s.%N"]] * 3)
        self.assertEqual(calls[0][0], "ssh")
        self.assert_clean()
        self.assert_private()

    def test_v3_on_osmocom_2_0_2_stock_tools(self):
        """KZ8C's Pi: Debian's rtl-sdr 2.0.2, whose rtl_sdr -D takes no value and is the Q branch; rtl_fm -E direct2."""
        self.station(RTL_TEST_V3, USAGE_OSMOCOM)
        rows, lines = self.record_rx()
        self.assertEqual(lines, [f"{LABEL}: rtl_test, rtl_sdr on the station over ssh; "
                                 "devices pass, sdr_overload pass, time pass"])
        self.assertEqual(self.values(rows["devices"])["RTL-SDR HF path"], "direct sampling, Q branch")
        self.assertEqual(self.values(rows["sdr_overload"])["RTL-SDR HF path"], "direct sampling, Q branch")
        self.assertEqual(self.values(rows["time"])["WWV heard"], "on 3 of 3")
        cmds = [c[-1] for c in self.calls() if c[0] == "ssh"]
        remote = cmds[-1][len("rm -rf -- "):]
        self.assertEqual(cmds[:3], [sc.RX_TEST, sc.RX_USAGE, sc.RX_REMOTE_MAKE])
        self.assertEqual(cmds[3:7],
                         [f"timeout 30 rtl_sdr -D -f 7150000 -s 2048000 -n 3584000 {remote}/overload.cu8"]
                         + [f"timeout 30 rtl_sdr -D -f {f} -s 250000 -n 1812500 {remote}/wwv-{n}.cu8"
                            for f, n in ((5020000, "low"), (10020000, "mid"), (15020000, "high"))])
        self.assertEqual(cmds[7], sc.RX_FM_USAGE)
        self.assertTrue(cmds[8].startswith("t0=$(date -u +%s.%N); { timeout 125 rtl_fm -E direct2 -M am -f 5000000 "
                                           "-s 8000 -; "), cmds[8])
        self.assertEqual([c for c in self.calls() if c[0] == "rtl_sdr"],
                         [["rtl_sdr", "-D", "-f", "7150000", "-s", "2048000", "-n", "3584000", f"{remote}/overload.cu8"]]
                         + [["rtl_sdr", "-D", "-f", str(f), "-s", "250000", "-n", "1812500", f"{remote}/wwv-{n}.cu8"]
                            for f, n in ((5020000, "low"), (10020000, "mid"), (15020000, "high"))])
        self.assert_clean()
        self.assert_private()

    def test_v4_tunes_hf_itself(self):
        self.station(RTL_TEST_V4, "")
        rows, _ = self.record_rx()
        self.assertEqual(self.values(rows["devices"])["RTL-SDR tuner"], "Rafael Micro 828D, RTL-SDR Blog V4")
        self.assertEqual(self.values(rows["devices"])["RTL-SDR HF path"], "the V4's own upconverter")
        cmds = [c[-1] for c in self.calls() if c[0] == "ssh"]
        self.assertNotIn(sc.RX_USAGE, cmds)
        sdr = [c for c in self.calls() if c[0] == "rtl_sdr"]
        self.assertEqual(len(sdr), 4)
        for c in sdr:
            self.assertNotIn("-D", c)
        self.assertNotIn(sc.RX_FM_USAGE, cmds)
        self.assertEqual([c for c in self.calls() if c[0] == "rtl_fm"],
                         [["rtl_fm", "-M", "am", "-f", "5000000", "-s", "8000", "-"]])
        self.assertEqual(rows["time"]["status"], "pass")
        self.assertEqual(rows["sdr_overload"]["status"], "pass")
        self.assert_clean()
        self.assert_private()

    def test_clipped_fails_overload(self):
        self.captures("clipped", "wwv", "wwv", "wwv")
        rows, lines = self.record_rx()
        self.assertEqual(rows["sdr_overload"]["status"], "fail")
        self.assertGreater(float(self.values(rows["sdr_overload"])["RTL-SDR samples at full scale, per million"]),
                           100_000)
        self.assertIn("sdr_overload fail", lines[0])

    def test_wwv_on_one_of_three_passes(self):
        self.captures("clean", "noise", "wwv-no-ticks", "noise")
        rows, _ = self.record_rx()
        v = self.values(rows["time"])
        self.assertEqual(rows["time"]["status"], "pass")
        self.assertEqual(v["WWV heard"], "on 1 of 3")
        self.assertEqual((v["WWV low ticks"], v["WWV mid ticks"], v["WWV high ticks"]), ("not heard", "no", "not heard"))
        self.assertEqual(v["WWV time band"], "mid")
        self.assertIn("-f 10000000 ", [c[-1] for c in self.calls() if c[0] == "ssh"][-3])

    def test_no_wwv_heard_is_not_run(self):
        self.captures("clean", "noise", "noise", "noise")
        rows, lines = self.record_rx()
        v = self.values(rows["time"])
        self.assertEqual(rows["time"]["status"], "not run")
        self.assertEqual((v["WWV heard"], v["WWV why"]), ("on 0 of 3", "no WWV heard"))
        self.assertIn("time not run", lines[0])
        self.assertFalse([k for k in v if k.startswith(("WWV time", "WWV station"))])
        self.assertFalse([c for c in self.calls() if c[0] in ("rtl_fm", "date")])
        self.assertEqual(len([c for c in self.calls() if c[0] == "scp"]), 1)  # no decoder copied
        self.assert_clean()

    def test_a_short_capture_is_not_measured(self):
        self.captures("short", "wwv", "short", "wwv")
        rows, _ = self.record_rx()
        self.assertEqual(rows["sdr_overload"]["status"], "not run")
        self.assertEqual(self.values(rows["sdr_overload"])["RTL-SDR why"], "the capture came back short")
        v = self.values(rows["time"])
        self.assertEqual((v["WWV heard"], v["WWV mid"]), ("on 2 of 3", "the capture came back short"))

    def test_a_failed_capture_is_not_measured(self):
        rows, _ = self.record_rx(FAKE_RTL_SDR_RC="1")
        self.assertEqual(rows["sdr_overload"]["status"], "not run")
        self.assertEqual(self.values(rows["sdr_overload"])["RTL-SDR why"], "rtl_sdr exit 1")
        self.assertEqual(self.values(rows["time"])["WWV why"], "no capture came back")
        self.assertFalse([c for c in self.calls() if c[0] == "scp"])
        self.assert_clean()

    def test_no_dongle_fails_devices_and_captures_nothing(self):
        for text, rc, why in ((RTL_TEST_NONE, "1", "no RTL-SDR found on USB"),
                              (RTL_TEST_BUSY, "1", "the dongle cannot be opened"),
                              ("bash: rtl_test: command not found\n", "127", "rtl_test is not installed")):
            self.station(text, USAGE_Q)
            rows, _ = self.record_rx(FAKE_RTL_TEST_RC=rc)
            self.assertEqual(rows["devices"]["status"], "fail")
            self.assertIn(why, self.values(rows["devices"])["RTL-SDR why"])
            for item in ("sdr_overload", "time"):
                self.assertEqual(rows[item]["status"], "not run")
            self.assertEqual([c[-1] for c in self.calls() if c[0] == "ssh"], [sc.RX_TEST])
            self.assert_clean()
            self.assert_private()
            os.unlink(self.log)

    def test_no_hf_path_measures_the_dongle_only(self):
        for text, usage, why in ((RTL_TEST_V3, USAGE_NO_D, "no Q-branch option"),
                                 (RTL_TEST_E4000, USAGE_Q, "no HF path is known for this tuner (Elonics E4000)")):
            self.station(text, usage)
            rows, _ = self.record_rx()
            self.assertEqual(rows["devices"]["status"], "pass")
            for item, key in (("sdr_overload", "RTL-SDR why"), ("time", "WWV why")):
                self.assertEqual(rows[item]["status"], "not run")
                self.assertIn(why, self.values(rows[item])[key])
            self.assertFalse([c for c in self.calls() if c[0] == "rtl_sdr"])
            self.assert_clean()
            os.unlink(self.log)

    def test_time_code_clock_out_fails(self):
        late = 1000 * (self.FIRST_LATE_S - sc.RX_FIRST_LAG_S / 2)   # the first-bytes estimate's own lean
        for offset, diff, minute in ((-2.0, -2000.0 + late, "yes"), (180.0, 180000.0 + late, "no"),
                                     (0.3, 300.0 + late, "yes"), (0.08, 80.0 + late, "yes")):
            self.time_code("good", offset)
            rows, lines = self.record_rx()
            tim = rows["time"]
            v = self.values(tim)
            self.assertEqual((tim["status"], v["WWV verdict"], v["WWV time decoded"]), ("fail", "fail", "yes"), offset)
            self.assertAlmostEqual(float(v["WWV station clock minus WWV, ms"]), diff, delta=1.0, msg=offset)
            self.assertEqual(v["WWV station minute matches"], minute)
            self.assertIn("time fail", lines[0])
            self.assert_clean()
            self.assert_private()

    def test_time_code_bracket_tight_and_fallback(self):
        """100 ms out: a fail when the first bytes were stamped (U about 12 ms), a pass on the start-stop fallback
        (U 200 ms), which the result names."""
        self.time_code("good", 0.1)
        rows, _ = self.record_rx()
        v = self.values(rows["time"])
        self.assertEqual((rows["time"]["status"], v["WWV station clock timed from"]), ("fail", "rtl_fm's first output"))
        self.assertLess(float(v["WWV station clock uncertainty, ms"]), 15)
        self.assert_clean()
        os.unlink(self.log)
        self.time_code("good", 0.1, stamped=False)
        rows, _ = self.record_rx()
        v = self.values(rows["time"])
        self.assertEqual((rows["time"]["status"], v["WWV station clock timed from"],
                          v["WWV station clock uncertainty, ms"], v["WWV station clock limit, ms"]),
                         ("pass", "rtl_fm's start and stop", "200", "250"))
        self.assertAlmostEqual(float(v["WWV station clock minus WWV, ms"]), 100.0, delta=1.0)
        self.assert_clean()

    def test_time_code_too_weak_is_not_run(self):
        self.time_code("weak", 0.02)
        rows, lines = self.record_rx()
        v = self.values(rows["time"])
        self.assertEqual((rows["time"]["status"], v["WWV heard"], v["WWV time decoded"], v["WWV time why"]),
                         ("not run", "on 3 of 3", "no", "time code not decoded: signal too weak"))
        self.assertNotIn("WWV station clock minus WWV, ms", v)
        self.assertIn("time not run", lines[0])
        self.assert_clean()

    def test_time_code_corrupted_frame_is_not_run(self):
        self.time_code("corrupt", 0.02)
        rows, _ = self.record_rx()
        v = self.values(rows["time"])
        self.assertEqual((rows["time"]["status"], v["WWV time decoded"], v["WWV time why"]),
                         ("not run", "no", "time code not decoded: the frame failed the format check "
                                           "(an unused bit set)"))
        self.assert_clean()

    def test_time_code_not_captured(self):
        """No Q-branch option in rtl_fm, or rtl_fm failing: not run, nothing decoded, the scratch removed."""
        self.station(RTL_TEST_V3, USAGE_Q, RTL_FM_USAGE_NO_Q)
        rows, _ = self.record_rx()
        v = self.values(rows["time"])
        self.assertEqual((rows["time"]["status"], v["WWV time why"]),
                         ("not run", "time code not captured: this rtl_fm has no Q-branch direct sampling option"))
        self.assertFalse([c for c in self.calls() if c[0] in ("rtl_fm", "date")])
        self.assertEqual(len([c for c in self.calls() if c[0] == "scp"]), 1)
        self.assert_clean()
        os.unlink(self.log)
        self.station(RTL_TEST_V3, USAGE_Q)
        rows, _ = self.record_rx(FAKE_RTL_FM_RC="1")
        v = self.values(rows["time"])
        self.assertEqual((rows["time"]["status"], v["WWV time why"]), ("not run", "time code not captured: rtl_fm exit 1"))
        cmds = [c[-1] for c in self.calls() if c[0] == "ssh"]
        self.assertFalse([c for c in cmds if c.startswith("python3")])
        self.assertTrue(cmds[-1].startswith("rm -rf -- "))
        self.assert_clean()

    def test_time_code_failures_record_nothing_and_leave_nothing(self):
        for fail, why in (("copy", "copying the time code decoder to the station failed"),
                          ("code-capture", "the time code capture's ssh step failed (exit 255)"),
                          ("decode", "the time code decoder on the station exited 127"),
                          ("junk", "the time code decoder's result cannot be read"),
                          ("fetch-code", "copying the time code result back failed")):
            self.time_code("good", 0.02)
            self.assert_refused(why, FAKE_FAIL=fail)
            self.assertTrue(self.calls()[-1][-1].startswith("rm -rf -- "), fail)
            os.unlink(self.log)

    def assert_refused(self, why, clean=True, **env):
        before = read_text(self.rpath, "rb")
        rows, text = self.record_rx(**env)
        self.assertIsNone(rows, text)
        self.assertIn(why, text)
        self.assertIn("nothing was recorded", text)
        self.assertEqual(read_text(self.rpath, "rb"), before)
        self.assertEqual(sorted(os.listdir(os.path.join(self.root, LABEL))), ["profile.json", "results.json"])
        if clean:
            self.assertEqual(os.listdir(self.home), [])

    def test_transport_failures_record_nothing_and_leave_nothing(self):
        self.assert_refused("cannot be reached over ssh (exit 255)", FAKE_FAIL="unreachable")
        self.assert_refused("copying the captures back failed", FAKE_FAIL="fetch")
        self.assertTrue(self.calls()[-1][-1].startswith("rm -rf -- "))
        self.assert_refused("the station's scratch was not removed (ssh exit 1)", clean=False, FAKE_FAIL="remove")
        self.assertTrue(self.calls()[-1][-1].startswith("rm -rf -- "))

    def test_refusals(self):
        rc, text = self.run("record", LABEL, "rx")
        self.assertEqual(rc, 2)
        self.assertIn("over ssh only", text)
        p = rtl_profile()
        p["receiver"]["kind"] = "rsp2"
        self.write_profile(p)
        self.assert_refused("not rtl-sdr")
        p["receiver"]["kind"] = "rtl-sdr"
        p["access"]["ssh_host"] = "unknown"
        self.write_profile(p)
        self.assert_refused("access.ssh_host is unknown")
        self.assertEqual(self.calls(), [])
        with unittest.mock.patch.dict(os.environ, self.env):
            self.write_profile(rtl_profile())
            self.assertEqual(self.run("record", LABEL, "rx", "--ssh")[0], 0)

    def test_shares_devices_and_time_with_e1(self):
        """e1 and rx each fill their own part of devices and time; neither run drops the other's part."""
        self.record(FakePc(pc_rows(devices={"status": "PASS", "devices": {"SDR 1": True}, "baseline": "written",
                                            "why": "1 device present"})))
        before = json.loads(read_text(self.rpath))["rows"]
        self.captures("clean", "noise", "noise", "noise")  # WWV not heard
        rows, _ = self.record_rx()
        dev, tim = rows["devices"], rows["time"]
        for row, e1_part in ((dev, before["devices"]), (tim, before["time"])):
            for r in e1_part["results"]:
                self.assertIn(r, row["results"])
            self.assertEqual(row["script"], f"e1 (scripts/m4_measure.sh --pc); rx (python3 -I {sc.RX_SCRIPT})")
        self.assertEqual(self.values(dev)["e1 verdict"], "pass")
        self.assertEqual(self.values(tim)["WWV verdict"], "not run")
        self.assertEqual((dev["status"], tim["status"]), ("pass", "pass"))  # WWV not heard is no fault of the clock
        self.assertEqual(rows["headroom"], before["headroom"])  # not rx's
        # rx again: its part replaced, e1's kept once
        self.captures("clipped", "wwv", "wwv", "wwv")
        rows, _ = self.record_rx()
        tim = rows["time"]
        self.assertEqual([r["label"] for r in tim["results"]].count("e1 verdict"), 1)
        self.assertEqual([r["label"] for r in tim["results"]].count("WWV heard"), 1)
        self.assertEqual(self.values(tim)["WWV heard"], "on 3 of 3")
        self.assertEqual(tim["script"].count("rx ("), 1)
        # e1 again, failing the devices: rx's part stays, the row fails
        self.record(FakePc(pc_rows(devices={"status": "FAIL", "devices": {"SDR 1": False}, "why": "missing"})))
        rows = json.loads(read_text(self.rpath))["rows"]
        dev = rows["devices"]
        v = self.values(dev)
        self.assertEqual((dev["status"], v["e1 verdict"], v["RTL-SDR verdict"], v["RTL-SDR answers"]),
                         ("fail", "fail", "pass", "yes"))
        self.assertEqual(dev["script"], f"rx (python3 -I {sc.RX_SCRIPT}); e1 (scripts/m4_measure.sh --pc)")
        self.assertEqual(self.values(rows["time"])["WWV heard"], "on 3 of 3")

    def test_e1_alone_is_unchanged(self):
        rows, _ = self.record(FakePc(pc_rows()))
        for row in rows.values():
            self.assertNotIn("e1 verdict", [r["label"] for r in row["results"]])


# record scan: ssh runs the real scan_summary.py in the station's scratch, with this fake ale-scan in place of the
# aarch64 one (which this host cannot run). Its words carry calls; none may leave the station.
FAKE_ALE_SCAN = r"""
import json, os, sys, time
argv = sys.argv[1:]
stop = float(argv[argv.index("--stop-at") + 1])
mode = os.environ.get("FAKE_SCAN_MODE", "ok")
say = lambda s: (sys.stderr.write(s + "\n"), sys.stderr.flush())
say("ale-scan: 9 channels in 9 windows, 2000000 S/s, bw 1600 kHz, dwell 0.5 s, 4 threads, x")
if mode == "nodongle":
    say("ale-scan: no RTL-SDR found")
    sys.exit(1)
say("ale-scan: source rtlsdr #0 (Generic RTL2832U OEM, tuner R820T)")
say("ale-scan: rtlsdr: direct sampling 2, gain 0.0 dB")
t = 1764900000.0
words = [(t, 7102.0, "TO", "ZZ9ZZZ", 6.0), (t + 0.4, 7102.0, "TIS", "NOCALL", 12.5),
         (t + 0.8, 7102.0, "TIS", "NOCALL", 14.0),                        # one frame on 7102
         (t + 30, 7102.0, "TWAS", "ZZ9ZZZ", 3.0),                         # a second, after a gap
         (t + 60, 14109.0, "TIS", "NOCALL", 20.0), (t + 60.4, 14109.0, "DATA", "ABC", 9.0),
         (t + 60.8, 14109.0, "REP", "DEF", 9.5)]                          # a third, on 14109
for u, khz, typ, chars, sinad in words:
    print(json.dumps({"utc": "x", "unix": u, "khz": khz, "type": typ, "chars": chars, "sinad": sinad}), flush=True)
say("ale-scan: window 3: rtlsdr overload (950 per million at the rail, peak -0.0 dBFS): gain 28.0 dB")
time.sleep(max(0.0, stop - time.time()) + 0.5)
say("ale-scan: rtlsdr: 2000 samples at the rail, 1 timeline breaks, gain 0.0 dB at the end")
"""
SCAN_RUN = r"""
m = re.match(r"^cd (\S+) && python3 -I scan_summary\.py --seconds (\S+) --out summary\.json -- \./ale-scan (.*)$", cmd)
if m:
    tree, secs, rest = m.groups()
    with open(os.path.join(tree, "ale-scan"), "rb") as f:
        if f.read(4) != b"\x7fELF" or not os.access(os.path.join(tree, "ale-scan"), os.X_OK):
            sys.exit(3)
    if not os.path.isfile(os.path.join(tree, "hfn-rtlsdr")):
        sys.exit(3)
    if fail == "run":
        sys.exit(int(os.environ["FAKE_RUN_RC"]))
    sys.exit(subprocess.run([sys.executable, "-I", "scan_summary.py", "--seconds", secs, "--out", "summary.json",
                             "--", sys.executable, "-I", os.environ["FAKE_ALE_SCAN"], *rest.split()],
                            cwd=tree, env=dict(os.environ, HOME=os.environ["FAKE_HOME"])).returncode)
"""
FAKE_SSH_SCAN = FAKE_SSH.replace('if fail == "unreachable" or', SCAN_RUN.strip("\n") + '\nif fail == "unreachable" or', 1)


def aarch64_elf(path, machine=183):
    """A file with an AArch64 ELF header, standing in for the cross-built ale-scan."""
    head = bytearray(64)
    head[:7] = b"\x7fELF\x02\x01\x01"
    head[18:20] = machine.to_bytes(2, "little")
    with open(path, "wb") as f:
        f.write(bytes(head))
    os.chmod(path, 0o755)


class TestRecordScan(ScannerPause, RecordBase):
    """record LABEL scan --ssh: ale-scan on an RTL-SDR station over ssh, its summary in the ale_scan row."""

    SECONDS = 1.5

    def setUp(self):
        super().setUp()
        p = rtl_profile()
        p["access"]["ssh_host"] = ALIAS
        self.write_profile(p)
        self.bin = os.path.join(self.tmp.name, "bin")
        self.home = os.path.join(self.tmp.name, "station-home")
        self.pi = os.path.join(self.tmp.name, "pi-scan")
        for d in (self.bin, self.home, self.pi):
            os.makedirs(d)
        for name, body in (("ssh", FAKE_SSH_SCAN), ("scp", FAKE_SCP), ("fake-ale-scan", FAKE_ALE_SCAN)):
            path = os.path.join(self.bin, name)
            with open(path, "w") as f:
                f.write(f"#!{sys.executable} -I\n{body}")
            os.chmod(path, 0o755)
        aarch64_elf(os.path.join(self.pi, "ale-scan"))
        self.log = os.path.join(self.tmp.name, "calls.log")
        self.env = {"PATH": self.bin + os.pathsep + os.environ.get("PATH", ""), "FAKE_LOG": self.log,
                    "FAKE_HOME": self.home, "FAKE_ALIAS": ALIAS, "FAKE_FAIL": "", "GALE_PI_OUT": self.pi,
                    "FAKE_ALE_SCAN": os.path.join(self.bin, "fake-ale-scan"), "TMPDIR": self.tmp.name}

    def record_scan(self, **env):
        lines = []
        with unittest.mock.patch.dict(os.environ, {**self.env, **env}):
            try:
                sc.cmd_record_scan(self.root, LABEL, out=lines.append, now=NOW, commit="0123456789ab",
                                   seconds=self.SECONDS)
            except sc.Refused as e:
                return None, str(e)
        return json.loads(read_text(self.rpath)), lines

    def assert_clean(self):
        self.assertEqual(os.listdir(self.home), [])
        self.assertEqual(sorted(os.listdir(os.path.join(self.root, LABEL))), ["profile.json", "results.json"])

    def record_it(self, **env):
        return self.record_scan(**env)

    def assert_nothing(self, why, **env):
        before = read_text(self.rpath, "rb")
        res, text = self.record_scan(**env)
        self.assertIsNone(res)
        self.assertIn(why, text)
        self.assertIn("nothing was recorded", text)
        self.assertEqual(read_text(self.rpath, "rb"), before)
        self.assertEqual(sorted(os.listdir(os.path.join(self.root, LABEL))), ["profile.json", "results.json"])
        return text

    def test_x86_scan_copies_the_matching_binary(self):
        x86 = os.path.join(self.tmp.name, "x86")
        os.mkdir(x86)
        aarch64_elf(os.path.join(x86, "ale-scan"), machine=62)
        result, why = self.record_scan(FAKE_ARCH="x86_64", GALE_X86_OUT=x86)
        self.assertIsNotNone(result, why)
        copied = [call for call in self.calls() if call[0] == "scp"][0]
        self.assertIn(os.path.join(x86, "ale-scan"), copied)
        self.assertNotIn(os.path.join(self.pi, "ale-scan"), copied)

    def test_a_scan_fills_its_row_with_counts_only(self):
        res, lines = self.record_scan()
        self.assertIsNotNone(res, lines)
        self.assertNotIn("extras", res)
        row = res["rows"][sc.SCAN_ROW]
        v = {r["label"]: r["value"] for r in row["results"]}
        self.assertEqual(row["status"], "pass")
        self.assertEqual((v["ALE words heard"], v["ALE frames heard"], v["ALE stations heard"],
                          v["ALE channels with a word"]), ("7", "3", "2", "2"))  # TIS NOCALL, TWAS ZZ9ZZZ
        self.assertEqual(v["ALE SINAD, dB, min / median / max"], "3 / 9.5 / 20")
        self.assertEqual(v["ALE scan ran"], "to the end")
        self.assertEqual(v["ALE scan, minutes"], "0.03")
        self.assertEqual(v["RTL-SDR HF path"], "direct sampling, Q branch")
        self.assertEqual(v["RTL-SDR timeline breaks"], "1")
        self.assertEqual(v["RTL-SDR visits stepped down for overload"], "1")
        self.assertGreater(float(v["RTL-SDR samples at the rail, per million"]), 0)
        for lab in ("ale-scan CPU, % of one core", "ale-scan CPU, % of the machine", "cores"):
            self.assertIn(lab, v)
        self.assertNotIn("ale-scan said", v)
        self.assertEqual((row["date"], row["commit"]), ("2026-12-04", "0123456789ab"))
        self.assertIn("ale-scan --source rtlsdr --plan plans/amateur/hfn-rtlsdr", row["script"])
        self.assertTrue(all(r["status"] == "not run" for k, r in res["rows"].items() if k != sc.SCAN_ROW))
        self.assertEqual(lines, [f"{LABEL}: ale-scan on the station's RTL-SDR over ssh, 0.03 min; ale_scan pass: "
                                 "3 frames, 2 stations"])
        # no call, no frequency left the station; the summary holds counts only
        text = read_text(self.rpath)
        for s in ("NOCALL", "ZZ9ZZZ", "7102", "14109", ALIAS):
            self.assertNotIn(s, text)
        for r in row["results"]:
            self.assertIsNone(sc.unsafe(r["label"], rtl_profile()), r)
            self.assertIsNone(sc.unsafe(r["value"], rtl_profile()), r)
        # the remote steps: mktemp, one scp of three files in, the run, summary.json alone back, rm
        calls = self.calls()
        ssh = [c[-1] for c in calls if c[0] == "ssh"]
        self.assertEqual(ssh[0], sc.SCAN_ARCH_PROBE)
        remote = ssh[-1][len("rm -rf -- "):]
        self.assertRegex(remote, r"^" + re.escape(self.home) + r"/gale-scan\.[A-Za-z0-9]{6}$")
        self.assertEqual(ssh, [sc.SCAN_ARCH_PROBE, sc.SCAN_REMOTE_MAKE,
                               f"cd {remote} && python3 -I scan_summary.py --seconds 1.5 --out summary.json -- "
                               "./ale-scan --source rtlsdr --plan hfn-rtlsdr",
                               f"rm -rf -- {remote}"])
        for c in calls:
            if c[0] == "ssh":
                self.assertEqual(c[1:8], ["-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o",
                                          "ServerAliveInterval=30", ALIAS])
        scp = [c for c in calls if c[0] == "scp"]
        self.assertEqual(len(scp), 2)
        self.assertEqual(scp[0][9:], [os.path.join(self.pi, "ale-scan"),
                                      os.path.join(sc.REPO, "plans", "amateur", "hfn-rtlsdr"),
                                      os.path.join(sc.REPO, "tools", "scan_summary.py"), f"{ALIAS}:{remote}/"])
        self.assertEqual(scp[1][9], f"{ALIAS}:{remote}/summary.json")
        self.assertEqual(len(scp[1]), 11)
        self.assert_clean()

    def test_the_export_carries_the_scan_row(self):
        self.record_scan()
        path = sc.cmd_export(self.root, LABEL, out=lambda _: None, now=NOW, commit="0123456789ab", public=True,
                             out_dir=self.tmp.name)
        text = read_text(path)
        doc = json.loads(text)
        self.assertEqual(sc.validate(doc, sc.template("export.schema.json")), [])
        by = {r["id"]: r for r in doc["rows"]}
        row = by["ale_scan"]
        v = {r["label"]: r["value"] for r in row["results"]}
        self.assertEqual((row["title"], row["group"], row["status"], row["reason"], row["waits_on"]),
                         ("ALE scan", "radio read", "pass", None, None))
        self.assertEqual((v["ALE frames heard"], v["ALE stations heard"]), ("3", "2"))
        self.assertEqual((row["date"], row["commit"]), ("2026-12-04", "0123456789ab"))
        self.assertIn("tools/station_char.py record LABEL scan --ssh", row["script"])
        for s in ("NOCALL", "ZZ9ZZZ", "7102", "14109", ALIAS):
            self.assertNotIn(s, text)
        self.assertNotIn("extras", text)
        rc, shown = self.run("show", LABEL)
        self.assertEqual(rc, 0)
        self.assertNotIn("extra ale_scan", shown)

    def test_a_station_that_has_not_scanned_shows_the_row_not_run(self):
        self.run("new", LABEL)
        self.write_profile(rtl_profile())
        row = {r["id"]: r for r in sc.export_doc(rtl_profile(), json.loads(read_text(self.rpath)), NOW, "x")["rows"]}[
            "ale_scan"]
        self.assertEqual((row["status"], row["reason"], row["waits_on"], row["results"]), ("not run", None, None, []))
        p = rtl_profile()
        p["access"]["ssh_host"] = "unknown"
        row = {r["id"]: r for r in sc.export_doc(p, json.loads(read_text(self.rpath)), NOW, "x")["rows"]}["ale_scan"]
        self.assertEqual((row["status"], row["waits_on"]), ("blocked", "station"))
        p = full_profile()  # an RSP2 station: no script puts a scan in the row yet
        row = {r["id"]: r for r in sc.export_doc(p, json.loads(read_text(self.rpath)), NOW, "x")["rows"]}["ale_scan"]
        self.assertEqual((row["status"], row["waits_on"]), ("blocked", "us"))

    def test_an_instance_with_the_old_extras_scan_still_loads(self):
        old = {"status": "pass", "results": [{"label": "ALE frames heard", "value": "9"}], "date": "2026-12-03",
               "script": "scan (old)", "commit": "abcdef012345"}
        doc = json.loads(read_text(self.rpath))
        del doc["rows"][sc.SCAN_ROW]  # an instance made before the row
        doc["extras"] = {"ale_scan": old}
        with open(self.rpath, "w") as f:
            json.dump(doc, f)
        lines = []
        sc.cmd_show(self.root, LABEL, out=lines.append)
        self.assertIn("extra ale_scan: pass (not exported)", lines)
        path = sc.cmd_export(self.root, LABEL, out=lambda _: None, now=NOW, commit="0123456789ab", public=True,
                             out_dir=self.tmp.name)
        by = {r["id"]: r for r in json.loads(read_text(path))["rows"]}
        self.assertEqual(by["ale_scan"]["status"], "not run")
        res, _ = self.record_scan()
        self.assertEqual(res["extras"]["ale_scan"], old)  # left as it was
        self.assertEqual(res["rows"][sc.SCAN_ROW]["status"], "pass")

    def test_a_call_or_frequency_in_scanner_output_does_not_reach_the_row(self):
        doc = {"ended": "stopped", "exit": 1, "seconds": 60, "words": 1, "frames": 1, "stations": 1, "channels": 1,
               "overload_visits": 0, "said": "heard NOCALL on 7102000 Hz serial A1B2C3D4E5"}
        status, found = sc.map_scan(doc)
        lines = []
        kept = sc.screened(sc.SCAN_ROW, found, rtl_profile(), lines.append)
        self.assertEqual(status, "fail")
        self.assertNotIn("ale-scan said", [r["label"] for r in kept])
        for r in kept:
            self.assertNotIn("NOCALL", r["value"])
            self.assertNotIn("7102", r["value"])
            self.assertIsNone(sc.unsafe(r["value"], rtl_profile()))
        self.assertTrue(lines)

    def test_no_dongle_is_a_fail_with_its_reason(self):
        res, _ = self.record_scan(FAKE_SCAN_MODE="nodongle")
        row = res["rows"][sc.SCAN_ROW]
        v = {r["label"]: r["value"] for r in row["results"]}
        self.assertEqual(row["status"], "fail")
        self.assertEqual(v["ALE scan ran"], "ended early, exit 1")
        self.assertEqual(v["ale-scan said"], "ale-scan: no RTL-SDR found")
        self.assertEqual(v["ALE words heard"], "0")
        self.assert_clean()

    def test_refused_before_any_remote_change(self):
        p = rtl_profile()
        p["access"]["ssh_host"] = ALIAS
        p["receiver"]["kind"] = "rsp2"
        self.write_profile(p)
        self.assert_nothing("not rtl-sdr")
        p["receiver"]["kind"] = "rtl-sdr"
        p["access"]["ssh_host"] = "unknown"
        self.write_profile(p)
        self.assert_nothing("access.ssh_host is unknown")
        p["access"]["ssh_host"] = ALIAS
        self.write_profile(p)
        os.unlink(os.path.join(self.pi, "ale-scan"))
        self.assert_nothing("build it with tools/build_pi_scan.sh")
        shutil_copy = __import__("shutil").copy
        shutil_copy("/bin/true", os.path.join(self.pi, "ale-scan"))  # this host's own: not AArch64
        self.assert_nothing("is not an AArch64 ELF")
        self.assert_nothing("unsupported station architecture", FAKE_ARCH="unknown")
        self.assertEqual([c[-1] for c in self.calls()], [sc.SCAN_ARCH_PROBE] * 3)

    def test_ssh_and_scp_failures_record_nothing_and_remove_the_scratch(self):
        self.assert_nothing("cannot be reached over ssh", FAKE_FAIL="make")
        for fail, why in (("copy", "copying ale-scan to the station failed"),
                          ("fetch", "copying the scan's summary back failed"),
                          ("run", "summarizer exited 7")):
            self.assert_nothing(why, FAKE_FAIL=fail, FAKE_RUN_RC="7")
            self.assertEqual(os.listdir(self.home), [], fail)
        self.assert_nothing("dropped the ssh session", FAKE_FAIL="run", FAKE_RUN_RC="255")
        text = self.assert_nothing("scratch was not removed", FAKE_FAIL="remove")
        self.assertNotIn(ALIAS, text)

    def test_only_over_ssh(self):
        rc, text = self.run("record", LABEL, "scan")
        self.assertEqual(rc, 2)
        self.assertIn("record scan runs on the station over ssh only", text)
        with self.assertRaises(sc.Refused):
            sc.cmd_record(self.root, LABEL, "scan", from_file="x", ssh=True)

    def test_a_malformed_summary_is_refused(self):
        for doc in ({}, {"ended": "to_the_end", "words": -1, "frames": 0, "stations": 0, "channels": 0,
                         "overload_visits": 0}, {"ended": "to_the_end", "words": "7"}, []):
            with self.assertRaises(sc.Refused):
                sc.map_scan(doc)


class TestScanRowPlan(Base):
    def test_the_row_applies_to_an_rtl_sdr_station_and_is_not_applicable_without_a_receiver(self):
        p = rtl_profile()  # rtl-sdr receive-only, ptt none
        st, parts = {it["id"]: (st, parts) for it, st, parts in sc.plan(p)}["ale_scan"]
        self.assertEqual(st, "applies")
        self.assertEqual(parts[0][0]["script"], sc.SCAN_SCRIPT)
        self.assertEqual(sc.template("checklist.json")["items"][[i["id"] for i in
                         sc.template("checklist.json")["items"]].index("ale_scan")]["group"], "radio_read")
        p["receiver"]["kind"] = "none"
        self.assertEqual(statuses(p)["ale_scan"][0], "n/a")
        p["receiver"]["kind"] = "rsp2"
        self.assertEqual(statuses(p)["ale_scan"][0], "no-script")
        p["receiver"]["kind"] = "rtl-sdr"
        p["access"]["ssh_host"] = "unknown"
        self.assertEqual(statuses(p)["ale_scan"][0], "blocked")
        self.assertEqual(sc.template("checklist.json")["version"], 2)


def walk_profile():
    """A tester station whose radio is on a USB CI-V cable: the radio walk's ports in the profile (issue #169)."""
    p = full_profile()
    p["cat"].update(interface="usb-serial", port="/dev/serial/by-id/usb-SECRETCAT-if00-port0")
    p["ptt"]["port"] = "/dev/serial/by-id/usb-SECRETPTT-if00-port0"
    p["sound_card"].update(kind="usb-other", device="plughw:CARD=Secret,DEV=0")
    p["radio"].update(family="icom-civ", data_file="ic746pro.json")
    p["access"] = {"ssh_host": ALIAS}
    return p


class TestWalkFields(Base):
    """ptt.port and sound_card.device: optional, private, set like any free-text field; the walk's checklist parts
    stand in for e2 and e12 on a station whose CAT is a USB cable rather than the SCU-17."""

    def test_optional_private_and_set(self):
        fields = sc.field_schemas(sc.template("profile.schema.json"))
        for f in ("ptt.port", "sound_card.device"):
            self.assertEqual(fields[f]["type"], "string")
            self.assertIn(f, sc.PRIVATE_TEXT)
        old = full_profile()
        del old["ptt"]["port"], old["sound_card"]["device"]  # an instance made before the fields
        self.assertEqual(sc.check_profile(old), [])
        self.assertEqual(sc.get_known(old, "ptt.port"), "unknown")
        self.run("new", LABEL)
        self.write_profile(old)
        rc, text = self.run("set", LABEL, "ptt.port", "/dev/serial/by-id/usb-SECRETPTT-if00-port0")
        self.assertEqual(rc, 0, text)
        rc, text = self.run("set", LABEL, "sound_card.device", "plughw:CARD=Secret,DEV=0")
        self.assertEqual((rc, text), (0, f"{LABEL}: sound_card.device recorded"))
        rc, text = self.run("show", LABEL)
        self.assertIn("ptt.port: recorded", text)
        self.assertNotIn("SECRET", text)

    def test_the_walk_parts(self):
        by = {it["id"]: parts for it, st, parts in sc.plan(walk_profile())}
        for item, idx in (("radio_identify", 0), ("ptt", 0)):
            q, s, r = by[item][idx]
            self.assertEqual((q["choice"], q["script"], s), (None, sc.WALK_SCRIPT, "applies"), (item, r))
        self.assertEqual(by["ptt"][1][0]["choice"], "e9", "the timing part is unchanged")
        p = walk_profile()
        del p["ptt"]["port"]
        st = {it["id"]: parts for it, _, parts in sc.plan(p)}
        self.assertEqual((st["ptt"][0][1], st["ptt"][0][2]), ("blocked", ["ptt.port unknown"]))
        self.assertEqual(st["radio_identify"][0][1], "applies")
        text = "\n".join(sc.plan_lines(walk_profile()))
        self.assertIn(f"no kiosk choice; {sc.WALK_SCRIPT}", text)
        self.assertNotIn("SECRET", text)
        self.assertNotIn(ALIAS, text)

    def test_the_scu17_station_keeps_e2_and_e12(self):
        by = {it["id"]: parts for it, st, parts in sc.plan(full_profile())}
        self.assertEqual(by["radio_identify"][0][0]["choice"], "e2")
        self.assertEqual(by["ptt"][0][0]["choice"], "e12")


class TestRtlPlan(Base):
    def test_rtl_sdr_parts_apply(self):
        p = rtl_profile()
        by = {it["id"]: (st, parts) for it, st, parts in sc.plan(p)}
        for item, name in (("devices", "the RTL-SDR answers"), ("sdr_overload", "samples at full scale"),
                           ("time", "WWV heard")):
            st, parts = by[item]
            mine = [(q, s) for q, s, _ in parts if q.get("script") == sc.RX_SCRIPT]
            self.assertEqual(len(mine), 1, item)
            self.assertTrue(mine[0][0]["name"].startswith(name.split(" (")[0]) or name in mine[0][0]["name"], item)
            self.assertEqual(mine[0][1], "applies", item)
        self.assertEqual(by["sdr_overload"][0], "applies")
        p["access"]["ssh_host"] = "unknown"
        self.assertEqual(statuses(p)["sdr_overload"], ("blocked", ["blocked"]))
        del p["access"]
        self.assertEqual(statuses(p)["sdr_overload"], ("blocked", ["blocked"]))  # an instance made before access
        text = "\n".join(sc.plan_lines(rtl_profile()))
        self.assertIn(f"no kiosk choice; {sc.RX_SCRIPT}", text)
        self.assertNotIn(ALIAS, text)

    def strip_rx(self):
        cl = json.loads(json.dumps(sc.template("checklist.json")))
        for it in cl["items"]:
            it["parts"] = [{k: v for k, v in q.items() if k != "instead"} for q in it["parts"] if "only" not in q]
        return cl

    def test_other_receivers_are_as_they_were(self):
        """RSP2, none, other and unknown: plan and export as the checklist without the rx parts gives them."""
        for kind in ("rsp2", "none", "other", "unknown"):
            for p in (full_profile(), receive_only_profile(), sc.blank_profile(sc.template("profile.schema.json"),
                                                                                LABEL)):
                p["receiver"]["kind"] = kind
                p["call"] = "NOCALL"
                self.assertEqual(sc.plan_lines(p), sc.plan_lines(p, self.strip_rx()), kind)
                res = {"rows": {}}
                a = sc.export_doc(p, res, NOW, "x")
                b = sc.export_doc(p, res, NOW, "x", checklist=self.strip_rx())
                self.assertEqual(a, b, kind)

    def test_template_rx_parts(self):
        cl = sc.template("checklist.json")
        fields = sc.field_schemas(sc.template("profile.schema.json"))
        rx = []
        for it in cl["items"]:
            for q in it["parts"]:
                for alt in q.get("instead", []) + ([q["only"]] if "only" in q else []):
                    self.assertIn(alt["field"], fields)
                    for v in alt["in"]:
                        self.assertIn(v, fields[alt["field"]]["enum"])
                    if "part" in alt:
                        rx.append((it["id"], alt["part"]))
                if "only" in q:
                    rx.append((it["id"], q))
        rx = [(i, q) for i, q in rx if q["script"] == sc.RX_SCRIPT]
        self.assertEqual(sorted(i for i, _ in rx), ["devices", "sdr_overload", "time"])
        for _, q in rx:
            self.assertEqual((q["choice"], q["script"]), (None, sc.RX_SCRIPT))
            for c in q["requires"]:
                self.assertIn(c["field"], fields)
        self.assertEqual(len(cl["items"]), 15)  # the ALE scan row, and no other new row


def unix(utc):
    return int(datetime.datetime.strptime(utc, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc).timestamp())


SHA_A, SHA_B, SHA_C = "a" * 40, "b" * 40, "c" * 40
REFLOG = f"{SHA_B} HEAD@{{{unix('2026-12-05T00:00:00Z')}}}\n{SHA_A} HEAD@{{{unix('2026-12-04T23:00:00Z')}}}\n"
LEAK_REFLOG = f"{SHA_C} HEAD@{{{unix('2026-12-05T05:00:00Z')}}}\n"


def eng_rec(what, utc, status, **kw):
    """A record as tools/eng_direct.py write_record keeps it."""
    code = {"ok": 0, "red": 1, "refused": 2}[status]
    return dict({"choice": what, "station": "station-a", "exit": code, "reason": kw.pop("reason", status), "utc": utc,
                 "status": status}, **kw)


IQ = {"carrier": {"offset_hz": 13.1, "found": True, "median_dbc": -36.58, "bound": False},
      "opposite": {"worst_dbc": -21.01, "worst_band_hz": [300.0, 400.0], "worst_is_bound": False},
      "passband": {"ref": "500-1500 Hz median", "minus3db_hz": [350.0, 2450.0], "minus6db_hz": [350.0, 2850.0]},
      "noise": {"lead_s": 5.3, "dbfs_per_hz": -126.92}, "rate": 2000000.0}
E3_REFUSED = eng_rec("e3 SDR clips", "2026-12-04T22:29:09Z", "refused", reason="refused: sdrplay.service is not active")
E3_OK = eng_rec("e3 SDR clips", "2026-12-04T23:57:25Z", "ok", samples=60000000, clipped=0, overloads=0, seconds=30)
E8_OK = eng_rec("e8 TX passband sweep", "2026-12-05T00:08:20Z", "ok",
                sweep={"f0_hz": 300.0, "f1_hz": 3000.0, "s": 20.0, "level_dbfs": -10.0},
                edges=[{"level_db": -3, "from_hz": 300.0, "from_is_sweep_start": False, "to_hz": 2493.0,
                        "to_is_sweep_end": False},
                       {"level_db": -6, "from_hz": 300.0, "from_is_sweep_start": True, "to_hz": 2903.0,
                        "to_is_sweep_end": False}],
                top_loss_db=-4.1, fit_k_ratio=0.9987, reason="measured: -6 dB from 300.0 Hz to 2903.0 Hz")
E10_RED = eng_rec("e10 drive level", "2026-12-05T00:09:19Z", "red", sdr_onset_dbfs=None, meter_onset_dbfs=None,
                  meter_why=None, follow_db_per_db=1.204,
                  stairs=[{"level_dbfs": -30.0, "compression_db": 0.49}, {"level_dbfs": -6.0, "compression_db": -2.33}],
                  reason="failed: the SDR reads no ALC onset at or below -6 dBFS")
E14_OK = eng_rec("e14 sweep leak (#132)", "2026-12-05T00:10:20Z", "ok", issue=132)
E15_SEND = eng_rec("e15 send (#133)", "2026-12-05T05:13:38Z", "refused", reason="refused: no go came: nothing was keyed")
E15_LEAK = eng_rec("e15 Har's leak (#133)", "2026-12-05T05:18:15Z", "ok", issue=133, iq_leak_exit=0,
                   pi_tx={"ptt_on": "2026-12-05T05:17:46.077Z", "lead_ms": 100, "audio_s": 20.4},
                   window_from_ptt=True, gangleri_clock_s=-5.59e-07, har_clock_s=9.92e-07)
E15_OWN = eng_rec("e15 own leak (#133)", "2026-12-05T06:02:10Z", "ok", issue=133, iq_leak_exit=0,
                  pi_tx={"ptt_on": "2026-12-05T06:01:41.077Z", "lead_ms": 100, "audio_s": 20.4},
                  window_from_ptt=True, sweep_s=20.0)
STEP_LINE = json.dumps({"utc": "2026-12-04T20:27:33Z", "sweep": {"f0_hz": 300.0}, "keyed_s": 20.5})


def jline(rec):
    return json.dumps(rec, separators=(",", ":"))


def bundle(dirs=(), files=None, reflog=REFLOG):
    """What ENG_READ prints: job dirs (result.json, iq_leak.json, step0-pc.json), the results files' lines, the
    reflog."""
    runs = [{"dir": f"d{i}", "result.json": r, "iq_leak.json": iq, "step0-pc.json": pc}
            for i, (r, iq, pc) in enumerate(dirs)]
    return {"runs": runs, "files": files or {}, "reflog": reflog}


class TestRecordEng(RecordBase):
    """record eng: a reference station's engineering kiosk records, read over ssh, with the reader faked."""

    def setUp(self):
        super().setUp()
        p = full_profile()
        p["access"]["ssh_host"] = ALIAS
        self.write_profile(p)
        self.reads = []

    def reader(self, by_host):
        def read(host):
            self.reads.append(host)
            got = by_host[host]
            if isinstance(got, Exception):
                raise got
            return json.loads(json.dumps(got))
        return read

    def record_eng(self, by_host, leak_from=None):
        lines = []
        try:
            sc.cmd_record_eng(self.root, LABEL, out=lines.append, leak_from=leak_from, reader=self.reader(by_host))
        except sc.Refused as e:
            return None, str(e)
        res = json.loads(read_text(self.rpath))
        self.assertEqual(sc.validate(res, sc.template("results.schema.json")), [])
        return res["rows"], lines

    @staticmethod
    def values(row):
        return {r["label"]: r["value"] for r in row["results"]}

    def test_the_latest_run_of_each_choice_fills_its_rows(self):
        own = bundle(dirs=[(E3_REFUSED, None, None), (E3_OK, None, None), (E8_OK, IQ, None), (E10_RED, None, None),
                           (E14_OK, IQ, None)],
                     files={"eng-direct.jsonl": [jline(E3_REFUSED), jline(E3_OK), jline(E8_OK)],
                            "tx-passband.jsonl": [STEP_LINE], "drive-level.jsonl": ["not json"]})
        rows, lines = self.record_eng({ALIAS: own})
        self.assertEqual(self.reads, [ALIAS])
        self.assertEqual(lines, [
            "skipped 1: drive-level.jsonl: not a record",
            "skipped 1: tx-passband.jsonl: no choice, status and time",
            "e14: no checklist row measures it; not recorded",
            f"{LABEL}: the engineering kiosk's records on the station over ssh; sdr_overload pass, tx_bandpass pass, "
            "drive_level fail"])
        r = rows["sdr_overload"]
        self.assertEqual((r["status"], r["date"], r["script"], r["commit"]),
                         ("pass", "2026-12-04", "e3 (python3 -I tools/eng_direct.py e3)", SHA_A[:12]))
        self.assertEqual(self.values(r), {"e3 status": "pass", "e3 samples at full scale": "0",
                                          "e3 SDR overloads": "0", "e3 capture, s": "30"})
        r = rows["tx_bandpass"]
        self.assertEqual((r["status"], r["date"], r["script"], r["commit"]),
                         ("pass", "2026-12-05", "e8 (python3 -I tools/eng_direct.py e8)", SHA_B[:12]))
        v = self.values(r)
        self.assertEqual(v["e8 band at -6 dB, Hz"], "300-2903 (reaches the sweep's start)")
        self.assertEqual(v["e8 band at -3 dB, Hz"], "300-2493")
        self.assertEqual((v["e8 fit ratio"], v["e8 top-edge loss, dB"], v["e8 sweep, Hz"]), ("0.9987", "-4.1", "300-3000"))
        self.assertEqual((v["e8 carrier, median dBc"], v["e8 passband -6 dB, Hz"], v["e8 noise, dBFS/Hz"]),
                         ("-36.58", "350-2850", "-126.92"))
        self.assertNotIn("e8 why", v)  # a run that passed carries no reason (its reason names Hz figures)
        r = rows["drive_level"]
        self.assertEqual((r["status"], r["script"]), ("fail", "e10 (python3 -I tools/eng_direct.py e10)"))
        v = self.values(r)
        self.assertEqual((v["e10 ALC onset by the SDR, dBFS"], v["e10 stairs"], v["e10 drive to, dBFS"],
                          v["e10 compression at the top, dB"], v["e10 why"]),
                         ("none", "2", "-6", "-2.33", "failed: the SDR reads no ALC onset at or below -6 dBFS"))
        for item in ("headroom", "radio_identify", "ptt", "whole_chain", "tuner"):
            self.assertEqual(rows[item]["status"], "not run", item)

    def test_refused_stays_refused(self):
        e2 = eng_rec("e2", "2026-12-05T01:00:00Z", "refused", reason="refused: the tool refused (exit 2)")
        rows, lines = self.record_eng({ALIAS: bundle(files={"eng-direct.jsonl": [jline(e2)]})})
        r = rows["radio_identify"]
        self.assertEqual((r["status"], r["script"]), ("refused", "e2 (python3 -I tools/radio_identify.py --cat)"))
        self.assertEqual(self.values(r), {"e2 status": "refused", "e2 why": "refused: the tool refused (exit 2)"})
        doc = sc.export_doc(*sc.load_instance(self.root, LABEL)[1:], NOW, "x")
        row = {x["id"]: x for x in doc["rows"]}["radio_identify"]
        self.assertEqual(row["status"], "not run")  # the site's statuses: the plan's, the refusal in the results
        self.assertEqual(row["results"], r["results"])
        self.assertEqual(sc.validate(doc, sc.template("export.schema.json")), [])
        # a later pass on the same choice replaces it; a refusal after a pass is the latest
        ok = eng_rec("e2", "2026-12-05T02:00:00Z", "ok")
        rows, _ = self.record_eng({ALIAS: bundle(files={"eng-direct.jsonl": [jline(e2), jline(ok)]})})
        self.assertEqual(rows["radio_identify"]["status"], "pass")
        late = eng_rec("e2", "2026-12-05T03:00:00Z", "refused", reason="refused: again")
        rows, _ = self.record_eng({ALIAS: bundle(files={"eng-direct.jsonl": [jline(e2), jline(ok), jline(late)]})})
        self.assertEqual(rows["radio_identify"]["status"], "refused")

    def test_a_row_of_two_choices(self):
        e12 = eng_rec("e12", "2026-12-05T01:00:00Z", "refused", reason="refused: no grant")
        e9 = eng_rec("e9 PTT timing", "2026-12-05T00:07:11Z", "ok", key_up_lead_ms=290.018, key_down_tail_ms=317.155)
        rows, _ = self.record_eng({ALIAS: bundle(files={"eng-direct.jsonl": [jline(e9), jline(e12)]})})
        r = rows["ptt"]
        self.assertEqual((r["status"], r["date"], r["commit"]), ("pass", "2026-12-05", SHA_B[:12]))
        self.assertEqual(r["script"], "e9 (python3 -I tools/eng_direct.py e9); e12 (python3 -I tools/bench_steps.py both)")
        self.assertEqual([x["label"] for x in r["results"]],
                         ["e9 status", "e9 key-up lead, ms", "e9 key-down tail, ms", "e12 status", "e12 why"])
        red = eng_rec("e12", "2026-12-05T02:00:00Z", "red", reason="failed: the line did not drop")
        rows, _ = self.record_eng({ALIAS: bundle(files={"eng-direct.jsonl": [jline(e9), jline(red)]})})
        self.assertEqual(rows["ptt"]["status"], "fail")

    def test_e1_reads_its_report_as_record_pc_does(self):
        rep = json.loads(read_text(self.report_file(pc_rows())))
        e1 = eng_rec("e1 PC checks", "2026-12-05T01:00:00Z", "ok", overall=rep["overall"])
        rows, _ = self.record_eng({ALIAS: bundle(dirs=[(e1, None, rep)])})
        for item in ("headroom", "time", "sound_card_clock", "devices"):
            self.assertEqual((rows[item]["status"], rows[item]["script"], rows[item]["commit"]),
                             ("pass", "e1 (python3 -I tools/eng_direct.py e1)", SHA_B[:12]), item)
        self.assertEqual(self.values(rows["sound_card_clock"])["e1 rate error, ppm"], "+1.23")
        # an exit that disagrees with its report is not recorded
        bad = dict(e1, exit=1, status="red")
        before = read_text(self.rpath, "rb")
        rows, lines = self.record_eng({ALIAS: bundle(dirs=[(bad, None, rep)])})
        self.assertIn("e1: its latest record cannot be read (e1 run at 2026-12-05T01:00:00Z exited 1 and its report "
                      f"says {rep['overall']}; nothing was recorded); not recorded", lines)
        self.assertEqual(read_text(self.rpath, "rb"), before)
        # without its report, the record's own status on each PC row
        rows, _ = self.record_eng({ALIAS: bundle(files={"eng-direct.jsonl": [jline(dict(e1, utc="2026-12-05T02:00:00Z"))]})})
        self.assertEqual(self.values(rows["devices"]), {"e1 status": "pass", "e1 overall": rep["overall"]})

    def test_the_leak_is_the_senders(self):
        sender = bundle(files={"eng-direct.jsonl": [jline(E15_SEND)]}, reflog="")
        recorder = bundle(dirs=[(E15_LEAK, IQ, None), (E8_OK, IQ, None)], reflog=LEAK_REFLOG)
        # without --leak-from, the sender's own record: it refused
        rows, _ = self.record_eng({ALIAS: sender})
        self.assertEqual((rows["tx_bandpass"]["status"], rows["tx_bandpass"]["commit"]), ("refused", "unknown"))
        rows, lines = self.record_eng({ALIAS: sender, "station-b": recorder}, leak_from="station-b")
        self.assertEqual(self.reads[-2:], [ALIAS, "station-b"])
        self.assertEqual(lines[-1], f"{LABEL}: the engineering kiosk's records on the station over ssh, and its leak "
                                    "records at the recording station; tx_bandpass pass")
        r = rows["tx_bandpass"]
        self.assertEqual((r["status"], r["date"], r["script"], r["commit"]),
                         ("pass", "2026-12-05", "e15 (python3 -I tools/eng_pair.py)", SHA_C[:12]))
        v = self.values(r)
        self.assertEqual((v["e15 recording station's clock offset, us"], v["e15 sending station's clock offset, us"],
                          v["e15 sender PTT lead, ms"], v["e15 window from the sender's PTT times"]),
                         ("-0.56", "0.99", "100", "yes"))
        self.assertFalse([k for k in v if k.startswith("e8")])  # the recorder's own e8 is not the sender's
        self.assertEqual(rows["ptt"]["status"], "not run")
        # recording the recorder itself: its leak record is the sender's, so it is skipped
        rows, lines = self.record_eng({ALIAS: recorder})
        self.assertIn("skipped 1: e15 records of a leak this station recorded for the sender", lines)
        self.assertFalse([x for x in rows["tx_bandpass"]["results"] if x["label"].startswith("e15")])
        self.assertEqual(rows["tx_bandpass"]["script"], "e8 (python3 -I tools/eng_direct.py e8)")

    def test_a_leak_recorded_on_the_station_s_own_sdr_is_its_own_run(self):
        own = bundle(dirs=[(E15_OWN, IQ, None)], reflog=LEAK_REFLOG)
        rows, lines = self.record_eng({ALIAS: own})
        self.assertNotIn("skipped 1: e15 records of a leak this station recorded for the sender", lines)
        r = rows["tx_bandpass"]
        self.assertEqual((r["status"], r["date"], r["commit"]), ("pass", "2026-12-05", SHA_C[:12]))
        v = self.values(r)
        self.assertEqual((v["e15 sender PTT lead, ms"], v["e15 window from the sender's PTT times"]), ("100", "yes"))
        self.assertFalse([k for k in v if "clock offset" in k], "one station: no offset between two clocks")
        # read as a recording station for another, it is not that station's leak
        rows, _ = self.record_eng({ALIAS: bundle(files={"eng-direct.jsonl": [jline(E15_SEND)]}, reflog=""),
                                   "station-b": own}, leak_from="station-b")
        self.assertEqual(rows["tx_bandpass"]["status"], "refused")

    def test_the_privacy_screen(self):
        p = full_profile()
        p["access"]["ssh_host"] = ALIAS
        p["radio"].update(make="Yaesu", model="FT-897D")
        self.write_profile(p)
        bad = dict(E10_RED, reason="failed: at 7150000 Hz, 7.15 MHz, by NOCALL on the Yaesu",
                   meter_why="serial AB12CD34EF")
        rows, lines = self.record_eng({ALIAS: bundle(files={"eng-direct.jsonl": [jline(bad)]})})
        self.assertIn("drive_level: dropped 'e10 why': it carries a frequency", lines)
        self.assertIn("drive_level: dropped 'e10 meter why': it carries a serial", lines)
        text = json.dumps(rows)
        for s in ("7150000", "MHz", "NOCALL", "Yaesu", "AB12CD34EF"):
            self.assertNotIn(s, text)
        self.assertEqual(rows["drive_level"]["status"], "fail")
        for row in rows.values():
            for x in row["results"]:
                self.assertIsNone(sc.unsafe(x["label"], p) or sc.unsafe(x["value"], p), x)
        self.assertNotIn(ALIAS, "\n".join(lines))

    def test_nothing_is_recorded_on_a_refusal(self):
        before = read_text(self.rpath, "rb")
        rows, why = self.record_eng({ALIAS: sc.Refused("the station's records cannot be read over ssh (exit 255); "
                                                       "nothing was recorded")})
        self.assertIsNone(rows)
        self.assertIn("exit 255", why)
        rows, why = self.record_eng({ALIAS: bundle(), "station-b": sc.Refused("no; nothing was recorded")},
                                    leak_from="station-b")
        self.assertIsNone(rows)
        rows, why = self.record_eng({}, leak_from="Not An Alias")
        self.assertEqual((rows, self.reads[-1:]), (None, ["station-b"]))
        self.assertIn("--leak-from is not an ssh alias", why)
        p = full_profile()
        self.write_profile(p)  # no access.ssh_host
        rows, why = self.record_eng({})
        self.assertIn("access.ssh_host is unknown", why)
        self.assertEqual(read_text(self.rpath, "rb"), before)

    def test_the_command_line(self):
        rc, text = self.run("record", LABEL, "eng")
        self.assertEqual((rc, text), (2, "refused: record eng reads the station's records over ssh only: give --ssh; "
                                         "nothing was recorded"))
        rc, text = self.run("record", LABEL, "eng", "--from", "x.json")
        self.assertEqual(rc, 2)
        rc, text = self.run("record", LABEL, "pc", "--ssh", "--leak-from", "station-b")
        self.assertEqual((rc, text), (2, "refused: --leak-from is for record eng only; nothing was recorded"))

    def test_reflog(self):
        moves = sc.reflog_moves(REFLOG + "garbage\n" + SHA_C[:7] + " HEAD@{1}\n")
        self.assertEqual(moves, [(unix("2026-12-04T23:00:00Z"), SHA_A), (unix("2026-12-05T00:00:00Z"), SHA_B)])
        self.assertEqual(sc.commit_at(moves, "2026-12-04T22:59:59Z"), "unknown")
        self.assertEqual(sc.commit_at(moves, "2026-12-04T23:00:00Z"), SHA_A[:12])
        self.assertEqual(sc.commit_at(moves, "2026-12-06T00:00:00Z"), SHA_B[:12])
        self.assertEqual(sc.reflog_moves(None), [])

    def test_every_e15_and_kiosk_choice_maps(self):
        items = sc.choice_items(sc.template("checklist.json"))
        self.assertEqual(items[sc.LEAK_STANDS_FOR], ["tx_bandpass"])
        self.assertEqual(items["e1"], ["headroom", "time", "sound_card_clock", "devices"])
        self.assertNotIn("e14", items)
        self.assertEqual(sc.LEAK_MENU_RE.search(sc.read_menu()).group(1), "tools/eng_pair.py")
        for c in sc.ENG_MAP:
            self.assertIn(sc.LEAK_STANDS_FOR if c == sc.LEAK_CHOICE else c, items, c)


class TestEngReadOverSsh(Base):
    """eng_read with ssh faked on PATH: it runs ENG_READ on the station's home and writes nothing there."""

    def setUp(self):
        super().setUp()
        self.run("new", LABEL)
        p = full_profile()
        p["access"]["ssh_host"] = ALIAS
        self.write_profile(p)
        self.bin = os.path.join(self.tmp.name, "bin")
        self.home = os.path.join(self.tmp.name, "station-home")
        os.makedirs(self.bin)
        for name, body in (("ssh", FAKE_SSH), ("scp", FAKE_SCP)):
            path = os.path.join(self.bin, name)
            with open(path, "w") as f:
                f.write(f"#!{sys.executable} -I\n{body}")
            os.chmod(path, 0o755)
        eng = os.path.join(self.home, "greybeard-ale", "local", "eng")
        for d, files in (("20261204T235651Z", {"result.json": E3_OK}),
                         ("20261205T000730Z", {"result.json": E8_OK, "iq_leak.json": IQ}),
                         ("20261205T001500Z", {})):
            os.makedirs(os.path.join(eng, d))
            for n, doc in files.items():
                with open(os.path.join(eng, d, n), "w") as f:
                    json.dump(doc, f)
        step0 = os.path.join(self.home, ".local", "share", "greybeard-ale", "step0")
        os.makedirs(step0)
        with open(os.path.join(step0, "eng-direct.jsonl"), "w") as f:
            f.write(jline(E3_OK) + "\n" + jline(E8_OK) + "\n")
        with open(os.path.join(step0, "tx-passband.jsonl"), "w") as f:
            f.write(STEP_LINE + "\n")
        self.log = os.path.join(self.tmp.name, "calls.log")
        self.env = {"PATH": self.bin + os.pathsep + os.environ.get("PATH", ""), "FAKE_LOG": self.log,
                    "FAKE_HOME": self.home, "FAKE_ALIAS": ALIAS, "GIT_CEILING_DIRECTORIES": self.home}

    def snapshot(self):
        out = {}
        for d, dirs, files in os.walk(self.home):
            for n in dirs + files:
                p = os.path.join(d, n)
                st = os.lstat(p)
                out[p] = (st.st_mode, st.st_size, st.st_mtime_ns,
                          hashlib.sha256(read_text(p, "rb")).hexdigest() if os.path.isfile(p) else None)
        return out

    def test_reads_and_writes_nothing(self):
        before = self.snapshot()
        with unittest.mock.patch.dict(os.environ, self.env):
            b = sc.eng_read(ALIAS)
        self.assertEqual(self.snapshot(), before)
        calls = [json.loads(x) for x in read_text(self.log).splitlines()]
        self.assertEqual(len(calls), 1)
        c = calls[0]
        self.assertEqual(c[:8], ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o",
                                 "ServerAliveInterval=30", ALIAS])
        self.assertEqual(len(c), 9)
        self.assertTrue(c[8].startswith("python3 -I -c "), c[8])
        self.assertNotRegex(c[8], r"\b(sudo|rm|mv|cp|tee|chmod|mkdir|open\([^)]*['\"][wa])")
        self.assertEqual([r["dir"] for r in b["runs"]], ["20261204T235651Z", "20261205T000730Z", "20261205T001500Z"])
        self.assertEqual(b["runs"][1]["result.json"], E8_OK)
        self.assertEqual(b["runs"][1]["iq_leak.json"], IQ)
        self.assertIsNone(b["runs"][2]["result.json"])
        self.assertEqual(b["files"]["tx-passband.jsonl"], [STEP_LINE])
        self.assertEqual(b["reflog"], "")
        runs, skipped = sc.eng_runs(b)
        self.assertEqual([r["choice"] for r in runs], ["e3", "e8"])  # each once: the job dir's copy
        self.assertIsNotNone(runs[1]["iq"])
        self.assertEqual(skipped, {"tx-passband.jsonl: no choice, status and time": 1})

    def test_record_eng_end_to_end(self):
        lines = []
        with unittest.mock.patch.dict(os.environ, self.env):
            sc.cmd_record_eng(self.root, LABEL, out=lines.append)
        rows = json.loads(read_text(os.path.join(self.root, LABEL, "results.json")))["rows"]
        self.assertEqual((rows["sdr_overload"]["status"], rows["tx_bandpass"]["status"]), ("pass", "pass"))
        self.assertEqual(rows["tx_bandpass"]["commit"], "unknown")  # no checkout: no reflog
        self.assertEqual(sorted(os.listdir(os.path.join(self.root, LABEL))), ["profile.json", "results.json"])

    def test_unreachable(self):
        with unittest.mock.patch.dict(os.environ, dict(self.env, FAKE_FAIL="unreachable")):
            with self.assertRaises(sc.Refused) as e:
                sc.eng_read(ALIAS)
        self.assertIn("exit 255", str(e.exception))
        with self.assertRaises(sc.Refused):
            sc.eng_read("10.0.0.1")


class TestPublicExport(Base):
    def test_no_call_named_by_label(self):
        self.run("new", LABEL)
        p = full_profile()
        self.write_profile(p)
        out = os.path.join(self.tmp.name, "out")
        os.mkdir(out)
        lines = []
        path = sc.cmd_export(self.root, LABEL, out, out=lines.append, now=NOW, commit="0123456789ab", public=True)
        self.assertEqual(os.path.basename(path), f"{LABEL}-20261204T2036Z.json")
        doc = json.loads(read_text(path))
        self.assertIsNone(doc["call"])
        self.assertNotIn("NOCALL", read_text(path))
        self.assertEqual(sc.validate(doc, sc.template("export.schema.json")), [])
        with self.assertRaises(sc.Refused):
            sc.cmd_export(self.root, LABEL, out, out=lines.append, now=NOW, commit="x", public=True)
        # the call unknown: the public copy still goes, the private one is refused
        p["call"] = "unknown"
        self.write_profile(p)
        rc, text = self.run("export", LABEL, "--out", out, "--public")
        self.assertEqual(rc, 0, text)
        rc, text = self.run("export", LABEL, "--out", out)
        self.assertEqual(rc, 2)
        self.assertIn("call is unknown", text)


if __name__ == "__main__":
    unittest.main(verbosity=1)
