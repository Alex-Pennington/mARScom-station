#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""scripts/build_image.sh ships a list of tools/*.py into the image. A tool there that imports
another module of tools/ needs that module shipped beside it, or it fails at import on the image
(gale-term imports gale_key.py at start, and gale_key.py imports the service tables' loader).

The build itself runs in a VM and is not run here. This reads the list out of the script and each
shipped tool's own imports (its top-level ones: an import inside try/except or a function is the
tool's to do without), and checks the list is closed.

  python3 -I -m unittest discover -s tests -p test_build_image_tools.py
"""
import ast
import os
import pathlib
import re
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOLS = pathlib.Path(REPO, "tools")


def shipped():
    """The tools the image gets: the names of the loop that installs src/tools/$t."""
    src = pathlib.Path(REPO, "scripts", "build_image.sh").read_text()
    m = re.search(r'^ +for t in ((?:[^\n]*\\\n)*[^\n]*); do\n\s+echo "\$t"\n +done > "\$PLAN/tools"', src, re.M)
    assert m, "the loop that installs tools/ into the image was not found"
    return sorted(m.group(1).replace("\\\n", " ").split())


def needs(name):
    """The modules of tools/ that tools/NAME imports at its top level."""
    out = set()
    for node in ast.parse((TOOLS / name).read_text()).body:
        mods = []
        if isinstance(node, ast.Import):
            mods = [a.name.split(".")[0] for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            mods = [node.module.split(".")[0]]
        out.update(m + ".py" for m in mods if (TOOLS / (m + ".py")).is_file())
    return out


class ShippedTools(unittest.TestCase):
    def test_the_list_is_read(self):
        got = shipped()
        self.assertIn("gale_key.py", got)
        self.assertIn("gale_term.py", got)
        for t in got:
            self.assertTrue((TOOLS / t).is_file(), t)

    def test_every_module_a_shipped_tool_imports_is_shipped_beside_it(self):
        got = set(shipped())
        missing = {t: sorted(needs(t) - got) for t in sorted(got) if needs(t) - got}
        self.assertEqual(missing, {}, "imported at the top of a shipped tool, and not in the image")

    def test_gale_key_has_the_service_tables_loader(self):
        self.assertIn("services.py", needs("gale_key.py"), "gale_key.py imports the loader")
        self.assertIn("services.py", shipped())


if __name__ == "__main__":
    unittest.main()
