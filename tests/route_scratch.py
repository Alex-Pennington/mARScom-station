# SPDX-License-Identifier: GPL-3.0-or-later
"""Use a fresh spool on each invocation, including CTest retries."""
import subprocess
import sys
import tempfile

with tempfile.TemporaryDirectory(prefix="station-route-") as scratch:
    subprocess.run([sys.argv[1], scratch], check=True)
