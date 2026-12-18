"""Overlay only reviewed station paths onto a disposable Phase 3 integration pair."""
from pathlib import Path
import json
import shutil
import subprocess
import sys


def git(root, *args):
    return subprocess.check_output(["git", "-C", root, *args], text=True).strip()


def require(ok, reason):
    if not ok:
        raise SystemExit(reason)


def assemble(base):
    station = Path(__file__).resolve().parents[1]
    source = base / "greybeard-ale-public"
    g, p = base / "pair/G", base / "pair/P"
    contracts = base / "mARScom-contracts"
    require(git(source, "rev-parse", "HEAD") == "9e790b613d5d88330b50681082e6b70f83ca57d8",
            "Wrong reference revision")
    require(not git(source, "status", "--porcelain"), "Changed reference")
    require(not git(g, "remote") and g.resolve() != source.resolve()
            and git(g, "write-tree") == "c72577b56147de00cdaa429c29990763918d7c92",
            "Expected the remote-free Phase 3 workspace")
    files = set(git(station, "ls-files", "src", "tools", "tests", "docs", "templates", "scripts",
                    "deploy", "examples", "plans", "firmware").splitlines())
    for child in ("mARScom-link", "mARScom-modem"):
        overlap = files.intersection(git(base / child, "ls-files").splitlines())
        require(not overlap, f"Duplicate ownership with {child}: {overlap}")
    modules = json.loads((contracts / "v1/G.layers.json").read_text())["modules"]
    required = {"src/" + name for name, owner in modules.items()
                if owner in {"ENGINE", "SCAN", "RADIO", "CAP", "CLOCK"} and name != "sdr_model.h"}
    required.update("tools/" + name + ".py" for name in
                    ("gale_rx", "gale_key", "scan_set", "scan_driver", "radio_drivers",
                     "radio_head", "cat_guard", "services", "channels", "ldg_tuner"))
    require(required <= files, f"Missing station components: {sorted(required - files)}")
    for name in files:
        target = g / name
        require(target.resolve().is_relative_to(g.resolve()) and not target.is_symlink(), name)
        if name in {"tests/test_slot_boundaries.py", "tests/route_scratch.py", "tests/test_gale_rx.py"}:
            continue
        require((source / name).read_bytes() == (station / name).read_bytes(), f"Extraction drift: {name}")
    for name in sorted(files):
        target = g / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(station / name, target)
    subprocess.run([sys.executable, "-B", contracts / "check.py", g, p], check=True)
    print(f"Verified {len(files)} station paths")


if __name__ == "__main__":
    assemble(Path(sys.argv[1]).resolve())
