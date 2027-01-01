# SPDX-License-Identifier: GPL-3.0-or-later
"""Inventory installer-owned files in the user's receiver tree. Never follow links or visit local/."""
import hashlib
import json
from pathlib import Path
import re
import sys


def inventory(root, units):
    if root.is_symlink():
        sys.exit(f"Refusing a linked receiver tree: {root}")
    for name in ("build", "plans", "scripts", "tools"):
        folder = root / name
        if folder.is_symlink():
            sys.exit(f"Refusing a linked receiver directory: {folder}")
        if folder.is_dir():
            yield folder
        for path in folder.rglob("*"):
            if path.is_symlink():
                sys.exit(f"Refusing a link in the receiver tree: {path}")
            if (path.is_file() or path.is_dir()) and "__pycache__" not in path.parts:
                yield path
    for path in units:
        if path.is_symlink():
            sys.exit(f"Refusing a linked unit: {path}")
        if path.is_file():
            yield path


def destinations(root, tree, units):
    """Only the destinations written by receiver_files can become ours."""
    yield from units
    for folder in ("plans", "tools"):
        yield root / folder
        for source in (tree / folder).rglob("*"):
            if "__pycache__" not in source.parts:
                yield root / source.relative_to(tree)
    yield root / "scripts"
    for name in ("ale_scan_alpha.sh", "station_scan.sh", "ale_engine_station.sh",
                 "lib_store.sh", "ale_records_station.sh", "ale_catchup_station.sh",
                 "station_values.py", "rtlsdr.enabled"):
        yield root / "scripts" / name
    yield root / "build"
    for name in ("ale-scan", "ale-engine"):
        yield root / "build" / name


def load_inventory(manifest, root, units):
    try:
        owned = json.loads(manifest.read_text())
        if not isinstance(owned, dict) or not owned:
            raise ValueError
        for name, digest in owned.items():
            path = Path(name)
            if path not in units and not any(path.is_relative_to(root / d)
                                             for d in ("build", "plans", "scripts", "tools")):
                raise ValueError
            if ".." in path.parts or (digest is not None and
                                     (not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest))):
                raise ValueError
        if (manifest.parent / "receiver.stamp").exists():
            for path in (*units, root / "build/ale-scan", root / "build/ale-engine",
                         root / "scripts/rtlsdr.enabled"):
                if owned.get(str(path)) is None:
                    raise ValueError
        return owned
    except (OSError, ValueError):
        sys.exit(f"Missing or invalid RTL-SDR inventory: {manifest}. Restore it before continuing.")


def main(action, state, root, tree, *units):
    manifest = state / "rtl-files.json"
    before = state / "rtl-before.json"
    # A package failure can precede the first copy. Only this explicit marker
    # permits removal without an inventory, never a completed installation.
    pending = state / "rtl-no-files"
    early = (pending.is_file() and not manifest.exists()
             and not (state / "receiver.stamp").exists())
    if early and action in ("validate", "remove"):
        if any(p.exists() for p in (*units, root / "build", root / "scripts")):
            sys.exit("Incomplete RTL-SDR installation: missing inventory.")
        return
    fresh = action == "before" and not (state / "owns-receiver").exists()
    owned = {} if fresh or early else load_inventory(manifest, root, units)
    current = {str(p): None if p.is_dir() else hashlib.sha256(p.read_bytes()).hexdigest()
               for p in inventory(root, units)}
    if action == "before":
        targets = set(map(str, destinations(root, tree, units)))
        for path, digest in current.items():
            if path in owned and owned[path] != digest:
                sys.exit(f"Receiver file changed locally: {path}")
            if path not in owned and digest is not None and path in targets:
                sys.exit(f"Receiver file already exists: {path}")
        before.write_text(json.dumps(sorted(targets - current.keys())))
        if fresh:
            if manifest.exists():
                sys.exit("Unexpected RTL-SDR inventory. Check the previous installation.")
            pending.touch()
    elif action == "after":
        allowed = set(json.loads(before.read_text())) | owned.keys()
        new = {p: h for p, h in current.items() if p in allowed}
        if not new:
            return
        temporary = manifest.with_suffix(".tmp")
        temporary.write_text(json.dumps(new))
        temporary.replace(manifest)
        pending.unlink(missing_ok=True)
        before.unlink()
    elif action == "validate":
        if any(str(p) not in owned for p in units if p.exists()):
            sys.exit("Incomplete RTL-SDR inventory: refusing to stop unowned units.")
    elif action == "remove":
        # Only unlink paths discovered here. Never use the manifest as a source of paths.
        for path, digest in current.items():
            if digest is not None and owned.get(path) == digest:
                Path(path).unlink()
        for path in sorted(current.keys() & owned.keys(), reverse=True):
            if current[path] is None and owned[path] is None and not any(Path(path).iterdir()):
                Path(path).rmdir()


if __name__ == "__main__":
    main(sys.argv[1], *map(Path, sys.argv[2:]))
