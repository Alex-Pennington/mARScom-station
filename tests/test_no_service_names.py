#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Build check: new code names no service. A service's name and rules live in its table
(docs/services.md; roadmap #18, section 4, "Services, not worlds").

  python3 -I tests/test_no_service_names.py                   the check
  python3 -I tests/test_no_service_names.py --write-baseline  rewrite the baseline

What is scanned: code files (SUFFIXES) under ROOTS. What is allowed to name a service, so is
not scanned: the tables (plans/), documents (docs/), tests and their fixtures (tests/).

The kiosk keeps its tests beside its source, so they are under a scanned root. A kiosk test
(is_test: vitest's own pattern, *.test.ts and *.test.tsx under apps/gale-web/src) is a test like
any in tests/ and is not scanned. Every other kiosk file is scanned, the stub core and the test
setup included, and no scanned kiosk file may import a test.

A proper name that happens to hold a service's word, and is no service rule, is allowed by its
exact text in its own file (ALLOWED below): the core repo's name, the core's description, a share
folder's name, the titles of cited documents and the published proofs wording. Only that exact
string is taken out before counting, so any other use of a service's name in the same file
still counts. tests/service_names_baseline.json holds a count only for a file another branch is
still sweeping; the check fails when a file not in it has a hit or a file has more hits than its
count, and --write-baseline rewrites it, so the counts only go down. The loader has no entry: it
must never name a service.

WORDS is what the check looks for, not a list of valid services: valid means "has a table".
"""
import json
import os
import re
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
BASELINE = os.path.join(HERE, "service_names_baseline.json")
ROOTS = ("tools", "src", "scripts", "apps/gale-web/src")
SUFFIXES = (".py", ".c", ".cpp", ".h", ".hpp", ".sh", ".ts", ".tsx", ".js")
SKIP_DIRS = ("node_modules", "__pycache__")
# "shares" is an English word, so only its capitalised service form counts.
WORDS = re.compile(r"(?<![A-Za-z])(?:(?i:amateur|mars|cfars)|SHARES)(?![A-Za-z])")
NEVER = ("tools/services.py",)
# The kiosk's tests: apps/gale-web/vite.config.ts, test.include, 'src/**/*.test.{ts,tsx}'.
KIOSK = "apps/gale-web/src"
TEST_SUFFIXES = (".test.ts", ".test.tsx")
# A module path that ends in .test, .test.ts or .test.tsx, in an import, export or require.
# Proper names, by their exact text and only in their own file: never a service rule.
REPO_NAME = "phoenix_nest_mars"            # the core's repository
SUITE_REPO = "mars-suite"                  # the guide docs repository name, not a service rule
CORE_NAME = "MARS message core"            # the core's own description of itself (its unit, its install)
SHARE_FOLDER = "MARS-S4538-3G-ALE"         # a folder on the uror share (the 3G ALE test bursts)
PROGRAM_NAME = "MARS-ALE"                  # the program whose database dump a .qrg file is
WORLD_DOC = "docs/amateur-world.md"        # a document's file name (the identity file's format)
RETIRED_PLAN = "amateur-plan"              # the name of a retired host-file key, accepted and ignored
ALLOWED = {
    # Generated spellings of the core's existing API command, not a service selector.
    "apps/gale-web/src/core/core-api.gen.ts": ("'mars_import',", "mars_import: { class: 'change' },"),
    "apps/gale-web/src/core/stub-roundtrip.ts": (REPO_NAME,),
    "apps/gale-web/src/core/stub.ts": (REPO_NAME,),
    "apps/gale-web/src/screens/steps/Steps.tsx": (REPO_NAME,),
    "scripts/build_image.sh": (REPO_NAME, CORE_NAME),
    "scripts/install_core.sh": (REPO_NAME, CORE_NAME),
    "scripts/install_gale_term.sh": (REPO_NAME, CORE_NAME),
    "src/ale_scan.cpp": (WORLD_DOC,),                      # the comment citing the identity file's document
    "tools/gale_key.py": (RETIRED_PLAN, REPO_NAME),        # the retired-key list; the core's repository in a comment
    "tools/gale_rx.py": (REPO_NAME,),
    "tools/harness_preflight.py": (REPO_NAME, "'test_amateur_world.py'"),  # the core repository in the refusal and a test filename in the required-binaries map
    "tools/link_quality.py": (REPO_NAME,),        # the core checkout key
    "tools/mode_table.py": (REPO_NAME,),          # the table's core commit field
    "tools/radio_head.py": (REPO_NAME,),                   # the unit's README, in the core's repository
    "tools/gale_term.py": (REPO_NAME,),
    "tools/agent_walk.py": (REPO_NAME, "side-loaded by MARS members"),
    "tools/deploy_station.py": ("MARS members side-load",),
    "tools/voice_leg.py": ("MARS members side-load",),
    "tools/rtp_send.py": (REPO_NAME,),            # reference to the unit wire implementation
    "tools/sis.py": (REPO_NAME,),                 # reference to the address packing implementation
    "tools/ale_leg.py": ("what a real MARS link does",),  # the roadmap quotation
    "tools/fresh_station.py": (REPO_NAME, SUITE_REPO),
    "tools/suite_release.py": (REPO_NAME,),  # exact core repository identifier in the paired release plan
    "tools/t1_inputs.py": (REPO_NAME,),
    "tools/build_pi_scan.sh": (REPO_NAME,),
    "scripts/m4_measure.sh": (REPO_NAME,),   # the core's repository: the Pi 5 build's toolchain (lines 35 and 101)
    "tools/station_char.py": ("plans/amateur/hfn-rtlsdr",),  # the fixed receiver replay plan
    "tools/tester_scan.py": ("plans/amateur/hfn-rtlsdr",),  # receiver-plan path in the module docstring
    "tools/ldg_tuner.py": (PROGRAM_NAME,),
    "tools/ale3g_tables.py": (SHARE_FOLDER,),
    "tools/fetch_testdata.py": (SHARE_FOLDER,),
    "tools/qrg_plan.py": (PROGRAM_NAME,),
    "tools/checkerboard.py": ("MARS region frequency matrix",),  # the source document's name
    # The published proofs page's wording, word for word (a cited document's title, and the core).
    "tools/proofs_report.py": ("the MARS Data Modem Primer", "which the MARS core uses"),
    # The UI audit (tools/ui_audit): the core's repository, which it reads with git show, and the
    # titles and verified quotes of the AM 6 documents it cites (--verify-standards checks the quotes
    # word for word against the library, so they cannot be reworded).
    "tools/ui_audit/coreref.py": (REPO_NAME,),
    "tools/ui_audit/simplecase.py": (REPO_NAME,),
    "tools/ui_audit/editable.py": (REPO_NAME, "call sign by the Chief Army MARS",
                                   "Technical Standards for MARS Stations", "MARS Global Address Book"),
    "tools/ui_audit/keymap.py": (REPO_NAME, "the Army MARS AM 6 set", "B Joint MARS Enterprise"),
    "tools/ui_audit/naming.py": (REPO_NAME, "Army MARS Call Sign System"),
    # The vocabulary audit's own search term: it looks for service names in the interface's text,
    # as WORDS does here in code. The term, its label and its pattern, exactly.
    "tools/ui_audit/vocab.py": (REPO_NAME, r'"MARS / SHARES / CFARS", r"\b(MARS|SHARES|CFARS)\b"'),
}
TEST_IMPORT = re.compile(r"""(?:from|import|require)\s*\(?\s*['"][^'"\n]*\.test(?:\.tsx?)?['"]""")


def is_test(rel):
    """True for a kiosk test file, by its repo-relative path."""
    rel = rel.replace(os.sep, "/")
    return rel.startswith(KIOSK + "/") and rel.endswith(TEST_SUFFIXES)


def count(rel, text):
    """The service names in one file's text, its ALLOWED strings taken out first."""
    for allowed in ALLOWED.get(rel.replace(os.sep, "/"), ()):
        text = text.replace(allowed, " ")
    return len(WORDS.findall(text))


def hits(repo=REPO):
    """{repo-relative path: number of service names} for every scanned file with any."""
    out = {}
    for root in ROOTS:
        for d, dirs, files in os.walk(os.path.join(repo, root)):
            dirs[:] = sorted(x for x in dirs if x not in SKIP_DIRS)
            for name in sorted(files):
                if not name.endswith(SUFFIXES):
                    continue
                path = os.path.join(d, name)
                rel = os.path.relpath(path, repo)
                if is_test(rel):
                    continue
                with open(path, encoding="utf-8", errors="replace") as f:
                    n = count(rel, f.read())
                if n:
                    out[rel] = n
    return out


class NoServiceNames(unittest.TestCase):
    def test_the_loader_names_no_service(self):
        found = hits()
        for path in NEVER:
            self.assertTrue(os.path.exists(os.path.join(REPO, path)), path)
            self.assertNotIn(path, found, "%s names a service" % path)

    def test_no_new_service_names(self):
        with open(BASELINE) as f:
            baseline = json.load(f)
        grown = ["%s: %d, baseline %d" % (p, n, baseline.get(p, 0))
                 for p, n in sorted(hits().items()) if n > baseline.get(p, 0)]
        self.assertEqual(grown, [], "code names a service outside a table; put the rule in the "
                         "table (docs/services.md)")

    def test_baseline_has_no_entry_for_the_loader(self):
        with open(BASELINE) as f:
            baseline = json.load(f)
        for path in NEVER:
            self.assertNotIn(path, baseline)

    def test_proper_names_still_count_service_literals(self):
        examples = {
            "apps/gale-web/src/core/core-api.gen.ts": "'mars_import',\nmars_import: { class: 'change' },",
            "apps/gale-web/src/core/stub.ts": REPO_NAME,
            "tools/ldg_tuner.py": PROGRAM_NAME,
            "tools/agent_walk.py": "side-loaded by MARS members",
            "tools/voice_leg.py": "MARS members side-load",
            "tools/ui_audit/vocab.py": r'"MARS / SHARES / CFARS", r"\b(MARS|SHARES|CFARS)\b"',
            "tools/ui_audit/naming.py": "Army MARS Call Sign System",
        }
        for path, name in examples.items():
            with self.subTest(path=path):
                self.assertEqual(count(path, name + "\nservice = 'mars'\n"), 1)
                self.assertGreater(count("tools/service_route.py", name), 0)

    def test_a_kiosk_test_is_a_test(self):
        for rel in ("apps/gale-web/src/core/stub.test.ts", "apps/gale-web/src/screens/compose.test.tsx",
                    "apps/gale-web/src/a.test.ts"):
            self.assertTrue(is_test(rel), rel)
        for rel in ("apps/gale-web/src/core/stub.ts", "apps/gale-web/src/core/stub-radio.ts",
                    "apps/gale-web/src/test-setup.ts", "apps/gale-web/src/test.ts",
                    "apps/gale-web/src/core/contest.ts", "apps/gale-web/src/core/a.test.js",
                    "apps/gale-web/src/core/a.test.ts.sh", "tools/a.test.ts", "scripts/a.test.tsx",
                    "src/a.test.ts", "tools/test_a.py"):
            self.assertFalse(is_test(rel), rel)

    def test_kiosk_tests_are_not_scanned_and_the_code_beside_them_is(self):
        with tempfile.TemporaryDirectory() as repo:
            for rel in ("apps/gale-web/src/core/a.ts", "apps/gale-web/src/core/a.test.ts",
                        "apps/gale-web/src/screens/b.test.tsx", "apps/gale-web/src/test-setup.ts",
                        "tools/c.test.ts", "tools/d.py"):
                path = os.path.join(repo, rel)
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "w") as f:
                    f.write("x = 'mars'\n")
            self.assertEqual(hits(repo), {"apps/gale-web/src/core/a.ts": 1,
                                          "apps/gale-web/src/test-setup.ts": 1,
                                          "tools/c.test.ts": 1, "tools/d.py": 1})

    def test_baseline_has_no_entry_for_a_test(self):
        with open(BASELINE) as f:
            baseline = json.load(f)
        self.assertEqual([p for p in sorted(baseline) if is_test(p)], [])

    def test_no_kiosk_code_imports_a_test(self):
        # A test is not scanned, so nothing that runs on the station may come from one.
        found = []
        for d, dirs, files in os.walk(os.path.join(REPO, KIOSK)):
            dirs[:] = sorted(x for x in dirs if x not in SKIP_DIRS)
            for name in sorted(files):
                rel = os.path.relpath(os.path.join(d, name), REPO)
                if not name.endswith(SUFFIXES) or is_test(rel):
                    continue
                with open(os.path.join(d, name), encoding="utf-8", errors="replace") as f:
                    if TEST_IMPORT.search(f.read()):
                        found.append(rel)
        self.assertEqual(found, [], "kiosk code imports a test file")

    def test_test_import(self):
        for text in ("import { x } from './a.test';", 'import x from "../core/a.test.ts"',
                     "await import('./b.test.tsx')", "export * from './a.test'",
                     "import './a.test';", "require('./a.test')"):
            self.assertTrue(TEST_IMPORT.search(text), text)
        for text in ("import { x } from './a';", "import { test } from 'vitest';",
                     "import x from './test-setup';", "import y from './latest';"):
            self.assertFalse(TEST_IMPORT.search(text), text)

    def test_an_allowed_name_is_its_exact_text_in_its_own_file_only(self):
        """A new use of a service's name in an allow-listed file still counts, and an allowed
        string counts in any other file."""
        self.assertEqual(count("tools/qrg_plan.py", "a MARS-ALE dump"), 0)
        self.assertEqual(count("tools/qrg_plan.py", "a MARS-ALE dump, and a mars rule"), 1)
        self.assertEqual(count("tools/qrg_plan.py", "a MARS ALE dump"), 1, "only the exact text")
        self.assertEqual(count("tools/other.py", "a MARS-ALE dump"), 1, "only in its own file")
        self.assertEqual(count("scripts/install_core.sh", "the MARS message core, amateur too"), 1)
        with tempfile.TemporaryDirectory() as repo:
            path = os.path.join(repo, "scripts", "install_core.sh")
            os.makedirs(os.path.dirname(path))
            with open(path, "w") as f:
                f.write("# the MARS message core (phoenix_nest_mars)\n")
            self.assertEqual(hits(repo), {})
            with open(path, "a") as f:
                f.write('[ "$W" = mars ] && x\n')
            self.assertEqual(hits(repo), {"scripts/install_core.sh": 1})

    def test_every_allowed_string_is_still_there(self):
        """An allow-list entry whose text has gone is stale: take it out."""
        for rel, names in sorted(ALLOWED.items()):
            with open(os.path.join(REPO, rel), encoding="utf-8", errors="replace") as f:
                text = f.read()
            for n in names:
                self.assertIn(n, text, rel)

    def test_baseline_holds_only_the_files_another_branch_sweeps(self):
        with open(BASELINE) as f:
            baseline = json.load(f)
        self.assertEqual(sorted(set(baseline) & set(ALLOWED)), [], "an allow-listed file has no count")

    def test_words(self):
        for text in ("amateur", "MARS", "is_mars", "CFARS-net", "SHARES", "'mars'"):
            self.assertTrue(WORDS.search(text), text)
        for text in ("shares the port", "marshal", "amateurs", "Marsden"):
            self.assertFalse(WORDS.search(text), text)


if __name__ == "__main__":
    if sys.argv[1:] == ["--write-baseline"]:
        with open(BASELINE, "w") as f:
            json.dump(hits(), f, indent=1, sort_keys=True)
            f.write("\n")
        sys.exit(0)
    unittest.main()
