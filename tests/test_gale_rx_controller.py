# SPDX-License-Identifier: GPL-3.0-or-later
"""Controller and scanner cases from the gale-rx suite."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_gale_rx  # noqa: E402


def load_tests(loader, suite, pattern):
    return test_gale_rx.load_part(loader, "controller")


if __name__ == "__main__":
    unittest.main()
