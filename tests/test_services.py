#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for tools/services.py, the one loader of the service tables (docs/services.md).

  python3 -I -m unittest tests.test_services

Each test copies tests/fixtures/services into a fresh directory under $TMPDIR and passes its own
uid as the trusted owner, so it runs as a non-root user. Production passes root. The amateur
table's values are compared with the rules gale_key.py coded until stage 1 item 4 moved them into
the table, kept here as the reference (docs/services.md, "Where each value comes from").
"""
import io
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import types
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
FIXTURES = os.path.join(HERE, "fixtures", "services")
TOOL = os.path.join(REPO, "tools", "services.py")
sys.path.insert(0, os.path.join(REPO, "tools"))

import gale_key  # noqa: E402
import services  # noqa: E402

UID = os.getuid()
AUTO_FREQ = 14_104_560  # made up (as test_gale_key): its 3 kHz USB passband is in a 97.221(b) segment
DATA_FREQ = 14_070_000  # made up: in the 20 m 97.305(c) data segment, outside every 97.221(b) one
FREQ = 14_234_560  # FT-897D OM p.65 example: in the 20 m band, outside its data segment


def fixture(name):
    with open(os.path.join(FIXTURES, name + ".json")) as f:
        return json.load(f)


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="services-test-")
        self.addCleanup(shutil.rmtree, self.dir)
        os.chmod(self.dir, 0o755)
        for name in sorted(os.listdir(FIXTURES)):
            if name.endswith(".json"):
                self.put(name, open(os.path.join(FIXTURES, name), "rb").read())
        services._aliased.clear()

    def put(self, name, data, mode=0o644):
        path = os.path.join(self.dir, name)
        if isinstance(data, dict):
            data = json.dumps(data)
        if isinstance(data, str):
            data = data.encode()
        with open(path, "wb") as f:
            f.write(data)
        os.chmod(path, mode)
        return path

    def load(self, **kw):
        kw.setdefault("owner_uid", UID)
        kw.setdefault("quiet", True)
        return services.load_all(self.dir, **kw)

    def assertRefused(self, name, why):
        """name is refused for why, and the fixture services still load."""
        tables = self.load()
        reasons = dict(services.refused())
        self.assertIn(name, reasons)
        self.assertIn(why, reasons[name])
        self.assertNotIn(name[:-len(".json")], tables)
        self.assertIn("amateur", tables)
        self.assertIn("test-svc", tables)


class Fixtures(Base):
    def test_payload_modes_are_optional_and_preserved(self):
        table = fixture("amateur")
        table["radio"]["payload_modes"] = ["75S", "75L", "600S"]
        self.put("amateur.json", table)
        loaded = self.load()
        self.assertEqual(loaded["amateur"]["radio"]["payload_modes"], ["75S", "75L", "600S"])
        self.assertNotIn("payload_modes", loaded["test-svc"]["radio"])

    def test_link_control_is_not_a_payload_mode(self):
        table = fixture("amateur")
        table["radio"]["payload_modes"] = ["ale"]
        self.put("invalid.json", dict(table, service="invalid"))
        self.assertRefused("invalid.json", "radio.payload_modes")

    def test_fixtures_load(self):
        self.assertEqual(sorted(self.load()), ["amateur", "test-svc"])
        self.assertEqual(services.refused(), [])
        self.assertEqual(services.names(), ["amateur", "test-svc"])

    def test_fixture_is_a_copy_of_the_master(self):
        with open(os.path.join(REPO, "plans", "services", "amateur.json"), "rb") as a, \
                open(os.path.join(FIXTURES, "amateur.json"), "rb") as b:
            self.assertEqual(a.read(), b.read())

    def test_env_names_the_directory(self):
        old = os.environ.get(services.DIR_ENV)
        os.environ[services.DIR_ENV] = self.dir
        try:
            self.assertEqual(sorted(services.load_all(owner_uid=UID, quiet=True)),
                             ["amateur", "test-svc"])
        finally:
            if old is None:
                del os.environ[services.DIR_ENV]
            else:
                os.environ[services.DIR_ENV] = old


# The rules tools/gale_key.py coded until stage 1 item 4 (docs/services.md, "Where each value comes
# from"): 47 CFR 97.301 bands (60 m left out), 97.305(c) data segments, 97.221(b) automatic-control
# segments, the 3 kHz USB passband, the 97.119 ID, the call-sign shape and the old defaults.
AMATEUR_BANDS_HZ = (
    (1_800_000, 2_000_000), (3_500_000, 4_000_000), (7_000_000, 7_300_000), (10_100_000, 10_150_000),
    (14_000_000, 14_350_000), (18_068_000, 18_168_000), (21_000_000, 21_450_000), (24_890_000, 24_990_000),
    (28_000_000, 29_700_000),
)
DATA_SEGMENTS_HZ = (
    (1_800_000, 2_000_000), (3_500_000, 3_600_000), (7_000_000, 7_125_000), (10_100_000, 10_150_000),
    (14_000_000, 14_150_000), (18_068_000, 18_110_000), (21_000_000, 21_200_000), (24_890_000, 24_930_000),
    (28_000_000, 28_300_000),
)
AUTO_SEGMENTS_HZ = (
    (3_585_000, 3_600_000), (7_100_000, 7_105_000), (10_140_000, 10_150_000),
    (14_095_000, 14_099_500), (14_100_500, 14_112_000), (18_105_000, 18_110_000),
    (21_090_000, 21_100_000), (24_925_000, 24_930_000), (28_120_000, 28_189_000),
)
AUDIO_HZ = 3000
AMATEUR_ADDRESS_RE = r"^[A-Z0-9]{1,15}$"


class VoiceModes(Base):
    def test_a_service_lists_its_voice_profiles_explicitly(self):
        child = dict(fixture("test-svc"), service="voice-bench")
        profiles = ["codec2-700c", "melpe-1200"]
        child["radio"]["voice_modes"] = profiles
        self.put("voice-bench.json", child)
        tables = self.load()
        self.assertEqual(tables["voice-bench"]["radio"]["voice_modes"], profiles)
        self.assertNotIn("voice_modes", tables["test-svc"]["radio"])

    def test_duplicate_and_unknown_voice_profiles_are_refused(self):
        child = dict(fixture("test-svc"), service="voice-bench")
        for profiles in (["codec2-700c", "codec2-700c"], ["unknown"], None):
            with self.subTest(profiles=profiles):
                child["radio"]["voice_modes"] = profiles
                self.put("voice-bench.json", child)
                self.assertRefused("voice-bench.json", "radio.voice_modes must be")


class AmateurMatchesTheRules(Base):
    """The values equal the rules gale_key.py coded before they moved into the table."""

    def setUp(self):
        super().setUp()
        self.load()
        self.t = services.get("amateur")

    def ranges(self, rs):
        return tuple(tuple(r) for r in rs)

    def test_radio(self):
        r = self.t["radio"]
        self.assertEqual(self.ranges(r["bands_hz"]), AMATEUR_BANDS_HZ)
        self.assertEqual(self.ranges(r["data_segments_hz"]), DATA_SEGMENTS_HZ)
        self.assertEqual(self.ranges(r["auto_segments_hz"]), AUTO_SEGMENTS_HZ)
        self.assertEqual(r["passband_hz"], AUDIO_HZ)
        self.assertEqual(r["default_mode"], "DIG")

    def test_park_channel_is_a_channel_of_the_public_hfn_plan(self):
        """Without a park channel a send gets no channel unless the radio already sits on an amateur
        one. The label is a public HFN channel, a USB dial the table's own data segment holds."""
        label = self.t["receive"]["park_channel"]
        self.assertTrue(label)
        chans = {}
        with open(os.path.join(REPO, self.t["receive"]["scan_plan"])) as f:
            for ln in f:
                w = ln.split()
                if len(w) >= 4 and w[0] == "chan":
                    chans[w[2]] = int(w[1])
        self.assertIn(label, chans)
        hz = chans[label]
        self.assertTrue(any(lo <= hz <= hi for lo, hi in self.t["radio"]["data_segments_hz"]))
        self.assertTrue(any(lo <= hz <= hi for lo, hi in self.t["radio"]["auto_segments_hz"]))

    def test_no_station_id(self):
        # Alex, 2026-11-29: no CW ID. The 2G ALE sounding identifies the station (MIL-STD-188-141B).
        self.assertIsNone(self.t["keying"]["station_id"])
        self.assertTrue(self.t["keying"]["listen_only_without_call"])  # the call is still required to key

    def test_keying(self):
        k = self.t["keying"]
        self.assertEqual(k["call_pattern"], AMATEUR_ADDRESS_RE)


class Refusals(Base):
    def test_group_writable_file(self):
        self.put("x.json", dict(fixture("test-svc"), service="x"), mode=0o664)
        self.assertRefused("x.json", "writable by group or others")

    def test_world_writable_file(self):
        self.put("x.json", dict(fixture("test-svc"), service="x"), mode=0o646)
        self.assertRefused("x.json", "writable by group or others")

    def test_file_not_root_s(self):
        st = types.SimpleNamespace(st_uid=1000, st_mode=0o100644)
        self.assertEqual(services._owner_problem(st, 0), "not owned by root")
        self.assertEqual(services._owner_problem(st, 1001), "not owned by uid 1001")
        self.assertIsNone(services._owner_problem(st, 1000))

    @unittest.skipIf(UID == 0, "root's own uid is the trusted one already")
    def test_a_dev_host_trusts_its_own_uid_only_with_the_unlocked_variable(self):
        # Boot defect (Har): the tables are the user's, the core runs --services-unlocked, and the
        # default owner (root) refused them for every Python reader.
        self.assertEqual(services.load_all(self.dir, quiet=True), {})
        self.assertEqual(services.refused()[0][1], "directory not owned by root")
        old = os.environ.get(services.UNLOCKED_ENV)
        os.environ[services.UNLOCKED_ENV] = "1"
        try:
            self.assertEqual(sorted(services.load_all(self.dir, quiet=True)), ["amateur", "test-svc"])
            # Still the owner and the write bits: another uid's table, or a group-writable one, is refused.
            self.assertEqual(services.load_all(self.dir, owner_uid=UID + 1, quiet=True), {})
            os.chmod(self.dir, 0o775)
            self.assertEqual(services.load_all(self.dir, quiet=True), {})
            self.assertIn("directory writable by group or others", services.refused()[0][1])
        finally:
            if old is None:
                os.environ.pop(services.UNLOCKED_ENV, None)
            else:
                os.environ[services.UNLOCKED_ENV] = old

    def test_the_unlocked_variable_is_only_the_value_1(self):
        for v in ("0", "", "yes", "true"):
            with self.subTest(v=v):
                os.environ[services.UNLOCKED_ENV] = v
                try:
                    self.assertEqual(services.trusted_uid(0), 0)
                finally:
                    del os.environ[services.UNLOCKED_ENV]

    def test_directory_of_another_owner_loads_nothing(self):
        self.assertEqual(self.load(owner_uid=UID + 1), {})
        self.assertEqual(services.refused(), [(self.dir, "directory not owned by uid %d" % (UID + 1))])

    def test_writable_directory_loads_nothing(self):
        os.chmod(self.dir, 0o775)
        self.assertEqual(self.load(), {})
        self.assertIn("directory writable by group or others", services.refused()[0][1])

    def test_missing_directory_loads_nothing(self):
        self.assertEqual(services.load_all(os.path.join(self.dir, "none"), owner_uid=UID, quiet=True), {})
        self.assertIn("cannot be opened", services.refused()[0][1])
        self.assertEqual(services.names(), [])

    def test_symlink(self):
        os.symlink(os.path.join(self.dir, "test-svc.json"), os.path.join(self.dir, "x.json"))
        self.assertRefused("x.json", "symbolic link")

    def test_fifo(self):
        os.mkfifo(os.path.join(self.dir, "x.json"), 0o644)
        self.assertRefused("x.json", "not a regular file")

    def test_directory_entry(self):
        os.mkdir(os.path.join(self.dir, "x.json"), 0o755)
        self.assertRefused("x.json", "not a regular file")

    def test_wrong_version(self):
        for v in (2, "1", True, 1.0):
            self.put("x.json", dict(fixture("test-svc"), service="x", version=v))
            self.assertRefused("x.json", "version must be version 1")

    def test_missing_column(self):
        t = dict(fixture("test-svc"), service="x")
        del t["transmit"]
        self.put("x.json", t)
        self.assertRefused("x.json", "missing column transmit")
        t = dict(fixture("test-svc"), service="x")
        del t["keying"]["identity_file"]
        self.put("x.json", t)
        self.assertRefused("x.json", "missing column keying.identity_file")

    def test_retired_keying_caps_are_ignored(self):
        t = dict(fixture("test-svc"), service="x")
        expected = t["keying"].copy()
        t["keying"].update(max_key_s="unused", keys_per_hour="unused")
        self.put("x.json", t)
        self.assertEqual(self.load()["x"]["keying"], expected)
        t["keying"]["key_per_hour"] = 1
        self.put("x.json", t)
        self.assertRefused("x.json", 'unknown key "keying.key_per_hour"')

    def test_unknown_key(self):
        self.put("x.json", dict(fixture("test-svc"), service="x", extra=1))
        self.assertRefused("x.json", 'unknown key "extra"')
        t = dict(fixture("test-svc"), service="x")
        t["radio"]["extra"] = 1
        self.put("x.json", t)
        self.assertRefused("x.json", 'unknown key "radio.extra"')
        t = dict(fixture("test-svc"), service="x")
        t["radio"]["default_sideband"] = "usb"  # dropped: all digital traffic is USB (#18)
        self.put("x.json", t)
        self.assertRefused("x.json", 'unknown key "radio.default_sideband"')

    def test_identity_columns_are_optional_and_checked(self):
        base = dict(fixture("test-svc"), service="x")
        self.assertNotIn("originator_prefix", base["messages"])
        self.assertNotIn("channel_designator", base["messages"])
        for pre, des in (("MARS STATION", "MMM"), ("A" * 32, "ZZZ"), ("AB-1 C2-D", "ABC")):
            with self.subTest(pre=pre, des=des):
                t = dict(base, messages=dict(base["messages"], originator_prefix=pre, channel_designator=des))
                self.put("x.json", t)
                tables = self.load()
                self.assertEqual(tables["x"]["messages"]["originator_prefix"], pre)
                self.assertEqual(tables["x"]["messages"]["channel_designator"], des)

    def test_wrong_type(self):
        cases = [
            (("worked",), "yes", "worked must be true or false"),
            (("display_name",), "", "display_name must be a non-empty string"),
            (("radio", "bands_hz"), [[12345000, 12345000.5]], "radio.bands_hz must be"),
            (("radio", "bands_hz"), [[12355000, 12345000]], "radio.bands_hz must be"),
            (("radio", "bands_hz"), [[100000, 200000]], "radio.bands_hz must be"),
            (("radio", "auto_segments_hz"), "none", "radio.auto_segments_hz must be"),
            (("radio", "passband_hz"), 0, "radio.passband_hz must be a whole number above 0"),
            (("keying", "call_pattern"), "^(TEST$", "keying.call_pattern must be a regular expression"),
            (("keying", "station_id"), {"interval_s": 600}, "missing column keying.station_id.margin_s"),
            (("priority", "radio"), 1.5, "priority.radio must be a whole number"),
            (("messages", "automatic_modes"), ["relay"], "messages.automatic_modes must be a list of"),
            (("messages", "reference_old_s"), 0, "messages.reference_old_s must be a whole number above 0"),
            (("messages", "reference_old_s"), 1.5, "messages.reference_old_s must be a whole number above 0"),
            (("messages", "names_private"), "yes", "messages.names_private must be true or false"),
            (("messages", "originator_prefix"), "mars station", "messages.originator_prefix must be capital words"),
            (("messages", "originator_prefix"), "MARS  STATION", "messages.originator_prefix must be capital words"),
            (("messages", "originator_prefix"), " MARS", "messages.originator_prefix must be capital words"),
            (("messages", "originator_prefix"), "MARS/STATION", "messages.originator_prefix must be capital words"),
            (("messages", "originator_prefix"), "A" * 33, "messages.originator_prefix must be capital words"),
            (("messages", "originator_prefix"), "", "messages.originator_prefix must be capital words"),
            (("messages", "originator_prefix"), None, "messages.originator_prefix must be capital words"),
            (("messages", "originator_prefix"), 7, "messages.originator_prefix must be capital words"),
            (("messages", "module"), "A B", "messages.module must be null, or 1 to 32 of a-z, 0-9 and -"),
            (("messages", "channel_designator"), "MM", "messages.channel_designator must be three capital letters"),
            (("messages", "channel_designator"), "MMMM", "messages.channel_designator must be three capital letters"),
            (("messages", "channel_designator"), "mmm", "messages.channel_designator must be three capital letters"),
            (("messages", "channel_designator"), "MM1", "messages.channel_designator must be three capital letters"),
            (("messages", "channel_designator"), "MMM\n", "messages.channel_designator must be three capital letters"),
            (("messages", "channel_designator"), None, "messages.channel_designator must be three capital letters"),
            (("receive", "trim"), "all", "receive.trim must be auto_only"),
            (("receive", "scan_plan"), None, "receive.scan_plan must be a non-empty string"),
            (("data",), [], "data is not an object"),
        ]
        for path, value, why in cases:
            with self.subTest(path=path, value=value):
                t = dict(fixture("test-svc"), service="x")
                obj = t
                for key in path[:-1]:
                    obj = obj[key]
                obj[path[-1]] = value
                self.put("x.json", t)
                self.assertRefused("x.json", why)

    def test_not_json(self):
        self.put("x.json", "{")
        self.assertRefused("x.json", "not a JSON object")
        self.put("x.json", "[]")
        self.assertRefused("x.json", "not a JSON object")
        self.put("x.json", json.dumps(dict(fixture("test-svc"), service="x")).replace('"radio": 30', '"radio": NaN'))
        self.assertRefused("x.json", "NaN")

    def test_duplicate_key(self):
        self.put("x.json", '{"version": 1, "version": 1}')
        self.assertRefused("x.json", "duplicate key")

    def test_service_is_the_file_name(self):
        self.put("x.json", fixture("test-svc"))
        self.assertRefused("x.json", "`service` does not equal the file name")

    def test_file_name_is_a_service_name(self):
        for name in ("Bad.json", "both.json", "1x.json", "a-very-long-name-x.json"):
            with self.subTest(name=name):
                self.put(name, fixture("test-svc"))
                self.assertRefused(name, "the file name is not a service name")
                os.unlink(os.path.join(self.dir, name))

    def test_other_files_ignored(self):
        self.put("README", "not a table")
        self.put(".x.json", "{")
        self.load()
        self.assertEqual(services.refused(), [])

    def test_refusal_is_logged_without_values(self):
        t = dict(fixture("test-svc"), service="x")
        t["radio"]["bands_hz"] = [[12355000, 12345000]]
        self.put("x.json", t)
        with self.assertLogs("greybeard.services", logging.ERROR) as cm:
            services.load_all(self.dir, owner_uid=UID)
        self.assertEqual(len(cm.output), 1)
        self.assertIn("x.json", cm.output[0])
        for v in ("12355000", "12345000", "12355", "12345"):
            self.assertNotIn(v, cm.output[0])


class Unknown(Base):
    def test_unknown_service(self):
        self.load()
        with self.assertRaises(services.ServiceError) as cm:
            services.get("nosuch")
        self.assertEqual(str(cm.exception), "no table for service `nosuch`")

    def test_never_a_default(self):
        self.load()
        for name in ("", "both", None, "AMATEUR", "amateur "):
            with self.subTest(name=name), self.assertRaises(services.ServiceError):
                services.get(name)

    def test_refused_file_is_unknown(self):
        os.chmod(os.path.join(self.dir, "test-svc.json"), 0o666)
        self.load()
        with self.assertRaisesRegex(services.ServiceError, "no table for service `test-svc`"):
            services.get("test-svc")

    def test_not_loaded(self):
        services._loaded = False
        with self.assertRaises(services.ServiceError):
            services.get("amateur")
        with self.assertRaises(services.ServiceError):
            services.names()


class WorldAlias(Base):
    def aliased(self):
        t = fixture("test-svc")
        t["world"] = t.pop("service")
        return t

    def test_file_with_world_loads_with_one_line_per_caller(self):
        self.put("test-svc.json", self.aliased())
        with self.assertLogs("greybeard.services", logging.WARNING) as cm:
            self.load(caller="one")
            self.load(caller="one")
            self.load(caller="two")
        self.assertEqual(len(cm.output), 2)
        self.assertIn("one", cm.output[0])
        self.assertIn("two", cm.output[1])
        t = services.get("test-svc")
        self.assertEqual(t["service"], "test-svc")
        self.assertNotIn("world", t)

    def test_file_with_both_equal(self):
        self.put("test-svc.json", dict(fixture("test-svc"), world="test-svc"))
        with self.assertLogs("greybeard.services", logging.WARNING):
            self.load()
        self.assertEqual(services.refused(), [])

    def test_file_with_both_different_is_refused(self):
        self.put("test-svc.json", dict(fixture("test-svc"), world="amateur"))
        self.load()
        self.assertEqual(dict(services.refused())["test-svc.json"],
                         "carries `service` and `world` with different values")

    def test_request(self):
        self.load()
        self.assertEqual(services.service_of({"service": "test-svc"})["service"], "test-svc")
        with self.assertLogs("greybeard.services", logging.WARNING) as cm:
            self.assertEqual(services.service_of({"world": "amateur"}, "core")["service"], "amateur")
            services.service_of({"world": "amateur", "service": "amateur"}, "core")
        self.assertEqual(len(cm.output), 1)
        for bad in ({"world": "amateur", "service": "test-svc"}, {}, {"world": "nosuch"},
                    {"service": "nosuch"}):
            with self.subTest(request=bad), self.assertRaises(services.ServiceError):
                services.service_of(bad, "core")


class Helpers(Base):
    def setUp(self):
        super().setUp()
        self.load()

    def test_shown(self):
        """A sentence for a person: the table's display_name when it is another word than the id."""
        self.put("amateur.json", dict(fixture("amateur"), display_name="Amateur"))
        self.load()
        self.assertEqual(services.shown("amateur"), "amateur")
        self.assertEqual(services.shown("nosuch"), "nosuch")
        self.put("amateur.json", dict(fixture("amateur"), display_name="ARS"))
        self.load()
        self.assertEqual(services.shown("amateur"), "ARS")

    def test_passband(self):
        self.assertEqual(services.passband(1000, 300), (1000, 1300))

    def test_inside(self):
        self.assertTrue(services.inside(5, 6, None))
        self.assertFalse(services.inside(5, 6, []))
        self.assertTrue(services.inside(5, 6, [[1, 4], [5, 6]]))
        self.assertFalse(services.inside(5, 7, [[1, 6], [7, 9]]))

    def test_amateur_keys(self):
        a = services.get("amateur")
        self.assertIsNone(services.key_refusal(a, AUTO_FREQ, automatic=True))
        self.assertIsNone(services.key_refusal(a, DATA_FREQ))
        self.assertIn("automatic-control", services.key_refusal(a, DATA_FREQ, automatic=True))
        self.assertIn("data segments", services.key_refusal(a, FREQ))
        self.assertIsNone(services.key_refusal(a, FREQ, data=False))
        self.assertIn("bands", services.key_refusal(a, 29_699_000, data=False))

    def test_test_svc_keys(self):
        t = services.get("test-svc")
        self.assertIsNone(services.key_refusal(t, 12_350_000))
        self.assertIn("bands", services.key_refusal(t, 12_353_000))
        self.assertIn("automatic-control", services.key_refusal(t, 12_350_000, automatic=True))
        t = dict(t, transmit=False)
        self.assertEqual(services.key_refusal(t, 12_350_000), "service test-svc only receives")


class CommandLine(Base):
    def run_main(self, *argv, owner_uid=UID):
        out = io.StringIO()
        return services.main(list(argv), owner_uid=owner_uid, out=out), out.getvalue()

    def test_list_prints_no_frequency(self):
        code, out = self.run_main("list", self.dir)
        self.assertEqual(code, 0)
        self.assertIn("amateur\n", out)
        self.assertIn("test-svc\n", out)
        self.assertIn("  radio.default_mode: \"DIG\"\n", out)
        self.assertNotIn("sideband", out)
        self.assertNotIn("_hz", out)
        for v in ("1800000", "12345000", "14095000"):
            self.assertNotIn(v, out)

    def test_check(self):
        self.assertEqual(self.run_main("check", self.dir), (0, "ok amateur\nok test-svc\n"))
        os.chmod(os.path.join(self.dir, "test-svc.json"), 0o666)
        code, out = self.run_main("check", self.dir)
        self.assertEqual(code, 1)
        self.assertIn("refused test-svc.json: writable by group or others", out)

    def test_check_empty(self):
        for name in os.listdir(self.dir):
            os.unlink(os.path.join(self.dir, name))
        self.assertEqual(self.run_main("check", self.dir), (1, "no service table loaded\n"))

    @unittest.skipIf(UID == 0, "run as root, the fixture copy is root's")
    def test_isolated_cli_trusts_only_root(self):
        r = subprocess.run([sys.executable, "-I", TOOL, "check", self.dir],
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 1)
        self.assertIn("directory not owned by root", r.stdout)


if __name__ == "__main__":
    unittest.main()
